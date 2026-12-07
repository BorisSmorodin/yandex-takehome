from __future__ import annotations


def test_package_imports() -> None:
    import app
    from app import (
        checkout,
        config,
        db,
        diff_paths,
        diff_positions,
        docker_client,
        dry_run,
        executor,
        github,
        health,
        inputs,
        jsonl,
        language,
        main,
        migrations,
        models,
        output_safety,
        poller,
        poller_entry,
        publisher,
        queue,
        review_schema,
        review_validation,
        runner,
        sweeper,
        webhook,
        webhook_payload,
        worker,
        worker_entry,
    )

    assert app.__name__ == "app"
    assert checkout.CheckoutManager is not None
    assert config.Settings is not None
    assert db.create_engine is not None
    assert diff_paths.changed_paths_from_diff is not None
    assert diff_positions.DiffPositions is not None
    assert docker_client.DockerSdkClient is not None
    assert dry_run.FixtureRunner is not None
    assert executor.ReviewExecutor is not None
    assert github.GitHubClient is not None
    assert health.readiness_checks is not None
    assert inputs.build_task_payload is not None
    assert jsonl.parse_jsonl is not None
    assert language.detect_review_language is not None
    assert main.create_app is not None
    assert migrations.head_revision is not None
    assert models.Base is not None
    assert output_safety.OutputSafety is not None
    assert poller.PollingService is not None
    assert poller_entry.main is poller.main
    assert publisher.Publisher is not None
    assert queue.QueueService is not None
    assert review_schema.ReviewJson is not None
    assert review_validation.validate_review_response is not None
    assert runner.OpenCodeRunner is not None
    assert sweeper.Sweeper is not None
    assert webhook.handle_webhook is not None
    assert webhook_payload.WebhookPayload is not None
    assert worker.Worker is not None
    assert worker.RunStage is not None
    assert docker_client.RunContainerRef is not None
    assert worker_entry.main is worker.main
