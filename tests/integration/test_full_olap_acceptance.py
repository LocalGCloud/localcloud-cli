from __future__ import annotations

import os
import time
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import grpc
import httpx
import pytest
from google.api_core.client_options import ClientOptions
from google.api_core.exceptions import NotFound
from google.auth.credentials import AnonymousCredentials
from google.cloud import bigquery, dataproc_v1, pubsub_v1, storage
from google.cloud.dataproc_v1.services.job_controller.transports import (
    JobControllerGrpcTransport,
)
from google.pubsub_v1.services.publisher.transports import PublisherGrpcTransport
from google.pubsub_v1.services.subscriber.transports import SubscriberGrpcTransport

from integration._support import (
    assert_loopback_url,
    controller_for,
    dataproc_container,
    exec_checked,
    get_bytes,
    parent_container,
    put_bytes,
    write_config,
)
from integration.scenario_support import (
    apply_scenario,
    checkpoint_project,
    get_scenario,
    scenario_artifact,
    verify_scenario,
)
from localcloud_cli.java_client import JavaMcpClient
from localcloud_cli.docker_runtime import VOLUME_NAME_LABEL


pytestmark = pytest.mark.docker


def _bigquery_client(project: str, endpoint: str) -> bigquery.Client:
    return bigquery.Client(
        project=project,
        credentials=AnonymousCredentials(),
        client_options={"api_endpoint": endpoint},
    )


def _storage_client(project: str, endpoint: str) -> storage.Client:
    return storage.Client(
        project=project,
        credentials=AnonymousCredentials(),
        client_options=ClientOptions(api_endpoint=endpoint),
    )


def _query_rows(client: bigquery.Client, sql: str) -> list[tuple]:
    return [tuple(row.values()) for row in client.query(sql).result(timeout=30)]


def _psql(container, database: str, sql: str) -> list[str]:
    output = exec_checked(
        container,
        [
            # Loopback TCP asks for the bundled role's password, which the runtime takes from its own environment.
            # The image has only the server's own client: Debian's /usr/bin/psql is a pg_wrapper link it removes.
            "sh",
            "-c",
            'PGPASSWORD="${LOCALCLOUD_PG_PASSWORD:-localcloud}" exec /usr/lib/postgresql/17/bin/psql "$@"',
            "psql",
            "-h",
            "127.0.0.1",
            "-p",
            "5391",
            "-U",
            "localcloud",
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-At",
            "-c",
            sql,
        ],
    )
    return [line for line in output.splitlines() if line]


def _cloudsql_summary(container, physical_database: str) -> list[str]:
    return _psql(
        container,
        physical_database,
        "SELECT customer_id || '|' || COUNT(*) || '|' || "
        "to_char(SUM(amount), 'FM999999990.00') FROM orders "
        "GROUP BY customer_id ORDER BY customer_id",
    )


def _driver_output(gcs: storage.Client, container, uri: str) -> str:
    """The job's driver output, for a failure message: objects under a gs:// prefix, or a file in the cluster."""
    try:
        if uri.startswith("gs://"):
            bucket, _, prefix = uri.removeprefix("gs://").partition("/")
            blobs = sorted(gcs.list_blobs(bucket, prefix=prefix), key=lambda blob: blob.name)
            return "".join(blob.download_as_bytes().decode("utf-8", errors="replace") for blob in blobs)
        return get_bytes(container, uri).decode("utf-8", errors="replace")
    except Exception as error:  # the output is context for a failure already being reported
        return f"(driver output at {uri} could not be read: {error})"


def _require_full_olap_prerequisites(runtime, image: str) -> None:
    memory = int(runtime.client.info().get("MemTotal", 0))
    if memory < 4 * 1024**3:
        pytest.fail(
            "full_olap_prerequisite_memory: Docker exposes less than 4 GiB "
            f"({memory} bytes)"
        )
    try:
        runtime.client.images.get(image)
    except Exception as error:
        pytest.fail(f"full_olap_prerequisite_localcloud_image: {error}")


def test_full_olap_sdk_checkpoint_restore_and_cleanup(tmp_path: Path) -> None:
    if os.environ.get("LOCALCLOUD_RUN_FULL_OLAP") != "1":
        pytest.skip("set LOCALCLOUD_RUN_FULL_OLAP=1 to run the 4 GiB Docker acceptance path")
    controller, runtime, image = controller_for(tmp_path)
    _require_full_olap_prerequisites(runtime, image)
    data_volume = f"olap-{uuid4().hex[:12]}"
    config = write_config(
        tmp_path,
        image,
        services=[
            "gcs",
            "bigquery",
            "logging",
            "monitoring",
            "cloudsql",
            "pubsub",
            "cloudfunctions",
            "cloudscheduler",
            "dataproc",
        ],
        data_volume=data_volume,
        data="ephemeral",
        docker_socket=True,
        seed=None,
        # Applying the scenario writes; restoring the checkpoint replaces data.
        mcp_write=True,
        mcp_destructive=True,
    )
    started = controller.start(config)
    target = controller.target(config)
    project = started["project"]
    user = started["user"]
    endpoint_map = target["endpoint_map"]
    gateway = target["url"]

    try:
        scenario_java = JavaMcpClient(gateway, project, user)
        # The scenario and its artifact names come from the runtime under test, never from a
        # copy in this repository.
        definition = get_scenario(scenario_java, "olap-application")
        assert definition["runtime"] == {"mode": "docker", "required": True}
        script = scenario_artifact(scenario_java, definition, "customer_order_summary.py")
        applied = apply_scenario(scenario_java, "olap-application", project)
        assert applied["project"] == project
        # Apply returns once the scenario's clusters run.
        running = [
            item if isinstance(item, str) else item.get("clusterName") or item.get("name")
            for item in applied["running_clusters"]
        ]
        assert any(str(name).endswith("analytics-spark") for name in running), running
        verify_scenario(
            scenario_java, "olap-application", project, endpoint_map
        )
        assert_loopback_url(gateway)
        parent = parent_container(runtime, config)
        parent.reload()
        assert parent.attrs["HostConfig"]["Memory"] >= 4 * 1024**3
        dataproc = dataproc_container(runtime, config)
        clusters_response = httpx.get(
            f"{gateway}/v1/projects/{project}/regions/us-central1/clusters",
            timeout=10,
        )
        clusters_response.raise_for_status()
        clusters = clusters_response.json()["clusters"]
        cluster = next(
            item
            for item in clusters
            if item["clusterName"] == "analytics-spark"
        )
        assert cluster["status"]["state"] == "RUNNING"
        # clusters.get and list return the public Cluster resource; the host
        # port the metrics server is published on is the metrics console's.
        consoles_response = httpx.get(
            f"{gateway}/v1/projects/{project}/regions/us-central1/"
            "clusters/analytics-spark/consoles",
            timeout=10,
        )
        consoles_response.raise_for_status()
        metrics_console_url = consoles_response.json()["consoles"]["metrics"]
        assert_loopback_url(metrics_console_url)
        metrics_host_port = urlparse(metrics_console_url).port
        assert metrics_host_port is not None and metrics_host_port > 0
        assert metrics_host_port != 9999

        metrics_url = f"http://127.0.0.1:{metrics_host_port}/metrics"
        metrics_response = httpx.get(metrics_url, timeout=10)
        metrics_response.raise_for_status()
        assert {
            "cpu_percent",
            "memory_usage_mb",
            "uptime_seconds",
        }.issubset(metrics_response.json())

        bq_endpoint = f"http://127.0.0.1:{endpoint_map['5388']}"
        gcs_endpoint = f"http://127.0.0.1:{endpoint_map['5382']}"
        pubsub_endpoint = f"127.0.0.1:{endpoint_map['5383']}"
        for endpoint in (bq_endpoint, gcs_endpoint, f"http://{pubsub_endpoint}"):
            assert_loopback_url(endpoint)

        bq = _bigquery_client(project, bq_endpoint)
        seeded_summary = _query_rows(
            bq,
            f"SELECT customer_id, COUNT(*) AS order_count, "
            f"ROUND(SUM(amount), 2) AS total_amount "
            f"FROM `{project}.agent_analytics.orders` "
            "GROUP BY customer_id ORDER BY customer_id",
        )
        assert seeded_summary == [
            ("cust-001", 2, 150.5),
            ("cust-002", 1, 80.0),
        ]

        physical = _psql(
            parent,
            "localcloud",
            "SELECT physical_name FROM cloudsql_databases "
            f"WHERE project_id='{project}' AND instance_id='analytics-postgres' "
            "AND database_name='analytics'",
        )
        assert len(physical) == 1
        physical_database = physical[0]
        assert _cloudsql_summary(parent, physical_database) == [
            "cust-001|2|150.50",
            "cust-002|1|80.00",
        ]
        _psql(
            parent,
            physical_database,
            "INSERT INTO orders (order_id, customer_id, amount, status) "
            "VALUES ('ord-acceptance', 'cust-002', 20.00, 'completed')",
        )
        accepted_cloudsql_summary = [
            "cust-001|2|150.50",
            "cust-002|2|100.00",
        ]
        assert _cloudsql_summary(parent, physical_database) == accepted_cloudsql_summary

        channel = grpc.insecure_channel(pubsub_endpoint)
        publisher = pubsub_v1.PublisherClient(
            transport=PublisherGrpcTransport(channel=channel)
        )
        subscriber = pubsub_v1.SubscriberClient(
            transport=SubscriberGrpcTransport(channel=channel)
        )
        topic = publisher.topic_path(project, "order-events")
        subscription = subscriber.subscription_path(project, "order-events-agent")
        published_id = publisher.publish(
            topic,
            b'{"event_id":"event-acceptance","event_type":"order.completed"}',
            source="olap-acceptance",
        ).result(timeout=10)
        pulled = subscriber.pull(
            request={"subscription": subscription, "max_messages": 10}, timeout=10
        )
        assert published_id
        assert any(
            message.message.data
            == b'{"event_id":"event-acceptance","event_type":"order.completed"}'
            for message in pulled.received_messages
        )
        subscriber.acknowledge(
            request={
                "subscription": subscription,
                "ack_ids": [message.ack_id for message in pulled.received_messages],
            }
        )

        gcs = _storage_client(project, gcs_endpoint)
        orders_jsonl = (
            gcs.bucket(f"{project}-olap-input")
            .blob("orders/orders.jsonl")
            .download_as_bytes(timeout=30)
        )
        put_bytes(dataproc, "/localcloud/tmp/cluster/orders.jsonl", orders_jsonl)
        put_bytes(
            dataproc,
            "/localcloud/tmp/cluster/customer_order_summary.py",
            script,
        )

        dataproc_channel = grpc.insecure_channel(gateway.removeprefix("http://"))
        dataproc_client = dataproc_v1.JobControllerClient(
            transport=JobControllerGrpcTransport(channel=dataproc_channel)
        )
        output_table = f"{project}.agent_analytics.customer_order_summary"
        with pytest.raises(NotFound):
            bq.get_table(output_table)
        submitted = dataproc_client.submit_job(
            request={
                "project_id": project,
                "region": "us-central1",
                "job": {
                    "reference": {"job_id": "olap-acceptance"},
                    "placement": {"cluster_name": "analytics-spark"},
                    "pyspark_job": {
                        "main_python_file_uri": (
                            "file:///localcloud/tmp/cluster/customer_order_summary.py"
                        ),
                        "args": [
                            "file:///localcloud/tmp/cluster/orders.jsonl",
                            "/localcloud/tmp/cluster/customer-order-summary.jsonl",
                        ],
                    },
                },
            },
            timeout=180,
        )
        # jobs.submit returns while the job runs, as Dataproc's does; the job is read until it ends.
        terminal = {
            dataproc_v1.JobStatus.State.DONE,
            dataproc_v1.JobStatus.State.ERROR,
            dataproc_v1.JobStatus.State.CANCELLED,
        }
        deadline = time.monotonic() + 300
        while True:
            final_job = dataproc_client.get_job(
                request={
                    "project_id": project,
                    "region": "us-central1",
                    "job_id": submitted.reference.job_id,
                },
                timeout=30,
            )
            if final_job.status.state in terminal or time.monotonic() > deadline:
                break
            time.sleep(2)
        if final_job.status.state != dataproc_v1.JobStatus.State.DONE:
            pytest.fail(
                f"Dataproc job ended in {final_job.status.state.name}: "
                f"{final_job.status.details}\n"
                f"{_driver_output(gcs, dataproc, final_job.driver_output_resource_uri)}"
            )
        output_summary = _query_rows(
            bq,
            f"SELECT customer_id, order_count, total_amount FROM `{output_table}` "
            "ORDER BY customer_id",
        )
        assert output_summary == [
            ("cust-001", 2, 150.5),
            ("cust-002", 1, 80.0),
        ]

        java = JavaMcpClient(gateway, project, user)
        checkpoint = checkpoint_project(java, project, "olap-baseline")
        # A checkpoint captures Cloud Storage, Pub/Sub, BigQuery and Firestore. Every other enabled service that a
        # reset clears is named as not captured, so Cloud SQL is reported, never silently left out.
        assert {"gcs", "pubsub", "bigquery"}.issubset(set(checkpoint["services"])), checkpoint
        assert "cloudsql" not in checkpoint["services"], checkpoint
        assert "cloudsql" in checkpoint["not_captured_services"], checkpoint

        bq.delete_table(output_table)
        with pytest.raises(NotFound):
            bq.get_table(output_table)
        _psql(
            parent,
            physical_database,
            "INSERT INTO orders (order_id, customer_id, amount, status) "
            "VALUES ('ord-mutated', 'cust-mutated', 999.00, 'completed')",
        )
        assert any("cust-mutated" in row for row in _cloudsql_summary(parent, physical_database))
        diff = java.tool("localcloud_diff_project", {"name": "olap-baseline"})
        assert diff["changed"] is True

        restored = java.tool(
            "localcloud_restore_project",
            {"name": "olap-baseline", "replace": True},
        )
        # Every captured service is restored. The result is partial because it names the enabled services a
        # checkpoint does not capture, which the restore leaves as they are.
        assert restored["service_states"] == {
            "bigquery": "restored",
            "gcs": "restored",
            "pubsub": "restored",
        }, restored
        assert restored["status"] == "partial_failure", restored
        assert "cloudsql" in restored["untouched_services"], restored
        assert _query_rows(
            bq,
            f"SELECT customer_id, order_count, total_amount FROM `{output_table}` "
            "ORDER BY customer_id",
        ) == output_summary
        # The restore replaces only what the checkpoint holds: the Cloud SQL row written after it is still there.
        assert any("cust-mutated" in row for row in _cloudsql_summary(parent, physical_database))
        reset = controller.reset(config)
        assert reset["status"] == "reset"
    finally:
        controller.stop(config)

    assert runtime.resolve(config) is None
    assert runtime.client.containers.list(
        all=True,
        filters={
            "label": f"{VOLUME_NAME_LABEL}={config.data_volume}"
        },
    ) == []
