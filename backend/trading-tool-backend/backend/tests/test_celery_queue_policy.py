import ast
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

from backend.celery_task.queue_policy import (
    ALLOWED_DEFAULT_TASKS,
    DEFAULT_QUEUE,
    DISPATCHER_TASK_NAME,
    LOGICAL_NAMED_QUEUES,
    NAMED_QUEUES,
    QUEUE_RATE_LIMITS,
    TASK_QUEUE_ROUTES,
    celery_task_annotations,
    celery_task_routes,
    rate_limit_summary_by_queue,
    resolve_task_queue,
    resolve_task_rate_limit,
    resolve_workload_class,
    unmapped_task_names,
)


def test_queue_policy_import_does_not_bootstrap_celery_worker():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import backend.celery_task.queue_policy; "
            "assert 'backend.celery_task.celery_app' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path(__file__).resolve().parents[2],
    )

    assert result.returncode == 0, result.stderr


def test_interactive_profile_registers_only_finn_tasks():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from backend.celery_task.celery_app import celery_app; "
            "assert 'backend.celery_task.finn_v2_task.process_finn_v2_run' in celery_app.tasks; "
            "assert 'backend.celery_task.market_task.fetch_market_data' not in celery_app.tasks",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=Path(__file__).resolve().parents[2],
        env={**__import__('os').environ, "TRADAMIND_CELERY_PROFILE": "finn"},
    )

    assert result.returncode == 0, result.stderr


def test_pm2_config_keeps_finn_isolated_and_bounds_background_queues():
    shared_ecosystem = Path(__file__).resolve().parents[4] / "ops" / "deploy" / "ecosystem.shared.js"
    script = (
        "const c=require(process.argv[1]);"
        "console.log(JSON.stringify({db:c.configuredDbMaximum,apps:c.createEcosystem('production').apps"
        ".filter(x=>x.name.startsWith('celery-worker')).map(x=>({name:x.name,args:x.args}))}));"
    )
    for topology in ("compact", "scaled"):
        env = os.environ.copy()
        env["TRADAMIND_WORKER_TOPOLOGY"] = topology
        env.pop("API_WORKERS", None)
        result = subprocess.run(["node", "-e", script, str(shared_ecosystem)],
                                env=env, text=True, capture_output=True, check=True)
        config = json.loads(result.stdout)
        workers = config["apps"]
        queues = [queue for worker in workers for queue in
                  worker["args"].split(" -Q ", 1)[1].split(" -n ", 1)[0].split(",")]
        assert sorted(queues) == sorted(NAMED_QUEUES)
        assert config["db"] <= 80
        finn = next(worker for worker in workers if worker["name"] == "celery-worker-finn-interactive")
        assert "-Q finn_interactive" in finn["args"]
        if topology == "scaled":
            critical = next(worker for worker in workers if worker["name"] == "celery-worker-execution-critical")
            reports = next(worker for worker in workers if worker["name"] == "celery-worker-report-generation")
            assert "-Q execution_critical" in critical["args"]
            assert "-Q report_generation" in reports["args"]
            assert "--pool=prefork" in finn["args"]
        else:
            assert len(workers) == 2
            assert all("--pool=solo" in worker["args"] for worker in workers)

    over_budget = {**os.environ, "TRADAMIND_WORKER_TOPOLOGY": "scaled", "API_WORKERS": "6"}
    result = subprocess.run(["node", "-e", script, str(shared_ecosystem)],
                            env=over_budget, text=True, capture_output=True)
    assert result.returncode != 0
    assert "exceeds budget" in result.stderr


def test_tracked_production_profile_selects_budgeted_scaled_topology():
    shared_ecosystem = Path(__file__).resolve().parents[4] / "ops" / "deploy" / "ecosystem.shared.js"
    script = (
        "const c=require(process.argv[1]);"
        "console.log(JSON.stringify({topology:c.WORKER_TOPOLOGY,"
        "api:c.API_WORKERS,db:c.configuredDbMaximum,"
        "apps:c.createEcosystem('production').apps.map(x=>x.name)}));"
    )
    env = os.environ.copy()
    for name in ("TRADAMIND_WORKER_TOPOLOGY", "API_WORKERS", "DB_CONNECTION_BUDGET"):
        env.pop(name, None)
    result = subprocess.run(["node", "-e", script, str(shared_ecosystem)],
                            env=env, text=True, capture_output=True, check=True)
    config = json.loads(result.stdout)
    assert config["topology"] == "scaled"
    assert config["api"] == 2
    assert config["db"] == 80
    assert len(config["apps"]) == 10
    assert "celery-worker-execution-critical" in config["apps"]


def test_worker_concurrency_is_centralized_in_shared_ecosystem_config():
    from pathlib import Path

    shared_ecosystem = Path(__file__).resolve().parents[4] / "ops" / "deploy" / "ecosystem.shared.js"
    source = shared_ecosystem.read_text()

    assert "const WORKER_CONCURRENCY = {" in source
    assert "background: 1" in source
    assert "finnInteractive: 1" in source


def test_celery_beat_uses_lightweight_publisher_profile():
    from pathlib import Path

    shared_ecosystem = Path(__file__).resolve().parents[4] / "ops" / "deploy" / "ecosystem.shared.js"
    source = shared_ecosystem.read_text()
    beat_block = source.split("name: beatWorker", 1)[1].split("max_memory_restart", 1)[0]

    assert 'TRADAMIND_CELERY_PROFILE: "api"' in beat_block


def test_all_named_queues_are_assigned_to_pm2_workers():
    from pathlib import Path

    production_ecosystem = Path(__file__).resolve().parents[4] / "ecosystem.production.config.js"
    shared_ecosystem = Path(__file__).resolve().parents[4] / "ops" / "deploy" / "ecosystem.shared.js"
    source = production_ecosystem.read_text() + "\n" + shared_ecosystem.read_text()

    for queue_name in NAMED_QUEUES:
        assert queue_name in source


def test_named_queues_include_default_and_workload_classes():
    assert NAMED_QUEUES == [
        "celery",
        "market_data",
        "scoring",
        "portfolio",
        "ai_generation",
        "report_generation",
        "finn_interactive",
        "execution_critical",
    ]
    assert LOGICAL_NAMED_QUEUES == NAMED_QUEUES


def test_task_queue_resolution_is_deterministic():
    assert resolve_task_queue("backend.celery_task.market_task.fetch_market_data") == "market_data"
    assert resolve_task_queue("backend.celery_task.market_task.materialize_asset_benchmark") == "market_data"
    assert resolve_task_queue("backend.celery_task.store_daily_scores_task.run_rule_based_daily_scores") == "scoring"
    assert resolve_task_queue("backend.celery_task.trading_bot_task.run_daily_trading_bot") == "execution_critical"
    assert resolve_task_queue("backend.celery_task.daily_report_task.generate_daily_report") == "report_generation"
    assert resolve_task_queue("backend.celery_task.store_daily_scores_task.retry_coach_feed_copy") == "celery"
    assert resolve_task_queue("backend.celery_task.finn_v2_task.warm_finn_v2_interactive_worker") == "finn_interactive"
    assert resolve_task_queue("unknown.task") == "celery"


def test_workload_class_resolution_follows_queue():
    assert resolve_workload_class("backend.celery_task.portfolio_snapshot_task.run_portfolio_snapshot") == "portfolio"
    assert resolve_workload_class("backend.celery_task.daily_report_task.generate_daily_report") == "report_generation"
    assert resolve_workload_class("unknown.task") == "default_fallback"


def test_rate_limit_resolution_follows_queue_policy():
    assert resolve_task_rate_limit("backend.celery_task.market_task.fetch_market_data") == "20/m"
    assert resolve_task_rate_limit("backend.celery_task.daily_report_task.generate_daily_report") == "6/m"
    assert resolve_task_rate_limit("backend.celery_task.trading_bot_task.run_daily_trading_bot") == "30/m"
    assert resolve_task_rate_limit("backend.celery_task.portfolio_snapshot_task.run_portfolio_snapshot") is None


def test_celery_task_routes_shape_matches_policy():
    routes = celery_task_routes()

    assert routes["backend.celery_task.market_task.fetch_market_data"] == {"queue": "market_data"}
    assert routes["backend.celery_task.trading_bot_task.run_daily_trading_bot"] == {"queue": "execution_critical"}
    assert set(routes.keys()) == set(TASK_QUEUE_ROUTES.keys())


def test_celery_task_annotations_are_explicit_and_non_global():
    annotations = celery_task_annotations()

    assert "*" not in annotations
    assert annotations["backend.celery_task.market_task.fetch_market_data"] == {"rate_limit": "20/m"}
    assert annotations["backend.celery_task.daily_report_task.generate_daily_report"] == {"rate_limit": "6/m"}
    assert annotations["backend.celery_task.trading_bot_task.run_daily_trading_bot"] == {"rate_limit": "30/m"}
    assert "backend.celery_task.portfolio_snapshot_task.run_portfolio_snapshot" not in annotations


def test_rate_limit_summary_by_queue_matches_policy():
    summary = rate_limit_summary_by_queue()

    assert summary["market_data"]["rate_limit"] == QUEUE_RATE_LIMITS["market_data"]
    assert summary["ai_generation"]["rate_limit"] == QUEUE_RATE_LIMITS["ai_generation"]
    assert summary["report_generation"]["rate_limit"] == QUEUE_RATE_LIMITS["report_generation"]
    assert summary["execution_critical"]["rate_limit"] == QUEUE_RATE_LIMITS["execution_critical"]
    assert summary["portfolio"]["rate_limit"] is None
    assert summary["scoring"]["throttled"] is False


def test_all_shared_tasks_are_routed_or_explicit_default():
    from pathlib import Path

    backend_root = Path(__file__).resolve().parents[1]
    task_names = set()

    for path in backend_root.rglob("*.py"):
        module_name = ".".join(path.relative_to(backend_root.parent).with_suffix("").parts)
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                if not isinstance(decorator.func, ast.Name) or decorator.func.id != "shared_task":
                    continue
                explicit_name = None
                for keyword in decorator.keywords:
                    if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                        explicit_name = keyword.value.value
                        break
                task_names.add(explicit_name or f"{module_name}.{node.name}")

    assert unmapped_task_names(task_names) == []
    assert DISPATCHER_TASK_NAME in ALLOWED_DEFAULT_TASKS


def test_beat_schedule_routes_dispatch_and_direct_tasks_to_policy_queue():
    from backend.celery_task.celery_app import celery_app

    for entry in celery_app.conf.beat_schedule.values():
        if entry["task"] == DISPATCHER_TASK_NAME:
            expected_queue = DEFAULT_QUEUE
        elif entry["task"] == "backend.celery_task.store_daily_scores_task.run_rule_based_daily_scores":
            expected_queue = DEFAULT_QUEUE
        else:
            expected_queue = resolve_task_queue(entry["task"])

        assert entry["options"]["queue"] == expected_queue


def test_watchlist_snapshot_refresh_is_scheduled_on_the_market_queue():
    from backend.celery_task.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["sync_configured_market_snapshots"]
    assert entry["task"] == "backend.celery_task.market_task.sync_configured_market_snapshots"
    assert entry["options"]["queue"] == resolve_task_queue(entry["task"])


def test_celery_publisher_stamps_published_at_header():
    from backend.celery_task.celery_app import stamp_task_publish_time

    headers = {}
    stamp_task_publish_time(headers=headers)

    assert "published_at" in headers
    assert headers["published_at"].endswith("+00:00")


def test_staging_queue_names_are_prefixed_consistently(monkeypatch):
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.delenv("CELERY_QUEUE_PREFIX", raising=False)

    import backend.celery_task.queue_policy as queue_policy

    reloaded = importlib.reload(queue_policy)
    try:
        assert reloaded.DEFAULT_QUEUE == "staging-celery"
        assert reloaded.NAMED_QUEUES == [
            "staging-celery",
            "staging-market_data",
            "staging-scoring",
            "staging-portfolio",
            "staging-ai_generation",
            "staging-report_generation",
            "staging-finn_interactive",
            "staging-execution_critical",
        ]
        assert reloaded.resolve_task_queue("backend.celery_task.trading_bot_task.run_daily_trading_bot") == "staging-execution_critical"
        assert reloaded.celery_task_routes()[
            "backend.celery_task.store_daily_scores_task.generate_coach_feed_copy"
        ]["queue"] == "staging-ai_generation"
    finally:
        monkeypatch.setenv("APP_ENV", "production")
        importlib.reload(queue_policy)
