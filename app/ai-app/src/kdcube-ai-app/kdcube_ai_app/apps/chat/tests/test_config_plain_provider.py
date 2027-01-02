from pathlib import Path

import pytest
import yaml

from kdcube_ai_app.apps.chat.sdk import config as sdk_config
from kdcube_ai_app.infra.secrets import build_secrets_manager_config


class _NoopSecretsManager:
    async def get_secret(self, key: str):
        return None


_REPOSITORY_ROOT = next(
    parent
    for parent in Path(__file__).resolve().parents
    if (parent / "AGENTS.md").is_file() and (parent / "agents").is_dir()
)
_SHIPPED_ASSEMBLIES = (
    Path("agents/claude/descriptors.template/assembly.yaml"),
    Path("agents/langgraph/descriptors.template/assembly.yaml"),
    Path("agents/native/descriptors.template/assembly.yaml"),
    Path("app/ai-app/deployment/assembly.yaml"),
    Path(
        "app/ai-app/src/kdcube-ai-app/builder_plugin/plugins/"
        "kdcube-builder/templates/assembly.yaml"
    ),
)


@pytest.mark.parametrize("relative_path", _SHIPPED_ASSEMBLIES)
def test_shipped_assemblies_start_from_the_migration_source(
    monkeypatch,
    relative_path: Path,
) -> None:
    assembly_path = _REPOSITORY_ROOT / relative_path
    document = yaml.safe_load(assembly_path.read_text(encoding="utf-8"))
    authority = document["auth"]["sessions"]["authority"]

    assert authority == {"backend": "redis-migration-source"}

    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))
    settings = sdk_config.Settings()

    assert settings.AUTH.SESSIONS.AUTHORITY.BACKEND == "redis-migration-source"
    assert settings.AUTH.SESSIONS.AUTHORITY.GENERATION_ID == ""
    assert settings.AUTH.SESSIONS.PLATFORM.BACKEND == "authority"


@pytest.mark.parametrize("component", ["ingress", "proc"])
def test_compose_assembly_uses_the_scanner_service(monkeypatch, component):
    assembly = _REPOSITORY_ROOT / "app/ai-app/deployment/assembly.yaml"
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly))
    monkeypatch.setenv("GATEWAY_COMPONENT", component)
    monkeypatch.setenv("CLAMAV_HOST", "localhost")

    av = sdk_config.Settings().PLATFORM.HOSTED_SERVICES.AV
    assert (av.CLAMAV_HOST, av.CLAMAV_PORT) == ("clamav", 3310)


def test_missing_session_authority_selector_keeps_the_migration_source(
    monkeypatch,
    tmp_path,
) -> None:
    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))

    settings = sdk_config.Settings()

    assert settings.AUTH.SESSIONS.AUTHORITY.BACKEND == "redis-migration-source"
    assert settings.AUTH.SESSIONS.AUTHORITY.GENERATION_ID == ""
    assert settings.AUTH.SESSIONS.PLATFORM.BACKEND == "authority"


@pytest.mark.parametrize("backend", ["authority", "redis"])
def test_platform_backend_is_independent_and_descriptor_owned(monkeypatch, tmp_path, backend):
    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text(yaml.safe_dump({"auth": {"sessions": {
        "authority": {"backend": "postgresql", "generation_id": "durable-authority-v1"},
        "platform": {"backend": backend},
    }}}), encoding="utf-8")
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))
    monkeypatch.setenv("AUTH_SESSIONS_PLATFORM_BACKEND", "invalid-env-override")

    settings = sdk_config.Settings()

    assert settings.AUTH.SESSIONS.PLATFORM.BACKEND == backend
    assert settings.AUTH.SESSIONS.AUTHORITY.BACKEND == "postgresql"
    assert settings.AUTH.SESSIONS.AUTHORITY.GENERATION_ID == "durable-authority-v1"


@pytest.mark.parametrize("backend", ["postgresql", "redsi", True, {"redis": True}])
def test_invalid_platform_backend_refuses_configuration(monkeypatch, tmp_path, backend):
    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text(yaml.safe_dump({"auth": {"sessions": {
        "platform": {"backend": backend},
    }}}), encoding="utf-8")
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))

    with pytest.raises(ValueError, match="BACKEND"):
        sdk_config.Settings()


def test_get_plain_reads_assembly_by_default(monkeypatch, tmp_path):
    for key in (
        "SECRETS_PROVIDER",
        "SECRETS_URL",
        "SECRETS_SERVICE_BACKEND",
        "KDCUBE_STORAGE_PATH",
        "CB_BUNDLE_STORAGE_URL",
        "REACT_WORKSPACE_IMPLEMENTATION",
        "REACT_WORKSPACE_GIT_REPO",
        "AI_REACT_CONTEXT_MAX_TOKENS",
        "AI_REACT_READ_VISIBLE_MAX_TEXT_SYMBOLS",
        "AI_REACT_READ_VISIBLE_MAX_TOKENS",
        "AI_REACT_READ_VISIBLE_MAX_BYTES",
        "AI_REACT_READ_VISIBLE_CONTEXT_FRACTION",
        "AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TEXT_SYMBOLS",
        "AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TOKENS",
        "AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_BYTES",
        "AI_REACT_EXEC_TEXT_PREVIEW_MAX_SYMBOLS",
        "AI_REACT_TOOL_RESULT_PREVIEW_MAX_TEXT_SYMBOLS",
        "AI_REACT_CACHE_KEEP_RECENT_TURNS",
        "AI_REACT_CACHE_KEEP_RECENT_INTACT_TURNS",
        "AI_REACT_WORKING_SUMMARY_ENABLED",
        "AI_REACT_PRUNED_TURN_SUMMARY_MODE",
        "CLAUDE_CODE_SESSION_STORE_IMPLEMENTATION",
        "CLAUDE_CODE_SESSION_GIT_REPO",
        "REDIS_TOPOLOGY",
    ):
        monkeypatch.delenv(key, raising=False)
    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text(
        yaml.safe_dump(
            {
                "secrets": {
                    "provider": "secrets-service",
                    "url": "http://kdcube-secrets:7777",
                    "service": {"backend": "host-vault"},
                },
                "storage": {
                    "kdcube": "s3://example/kdcube",
                    "bundles": "s3://example/bundles",
                    "workspace": {"type": "git", "repo": "https://example.com/workspace.git"},
                    "claude_code_session": {"type": "git", "repo": "https://example.com/sessions.git"},
                },
                "ai": {
                    "react": {
                        "context_max_tokens": 70000,
                        "read_visible_max_text_symbols": 32000,
                        "read_visible_max_tokens": 9000,
                        "read_visible_max_bytes": 123456,
                        "read_visible_context_fraction": 0.12,
                        "knowledge_read_visible_max_text_symbols": 64000,
                        "knowledge_read_visible_max_tokens": 16000,
                        "knowledge_read_visible_max_bytes": 234567,
                        "exec_text_preview_max_symbols": 6000,
                        "tool_result_preview_max_text_symbols": 7000,
                        "cache_keep_recent_turns": 4,
                        "cache_keep_recent_intact_turns": 1,
                        "working_summary_enabled": True,
                        "pruned_turn_summary_mode": "working_summary",
                    }
                },
                "frontend": {"routes_prefix": "/platform"},
                "auth": {
                    "sessions": {
                        "authority": {
                            "backend": "postgresql",
                            "generation_id": "durable-authority-v1",
                        }
                    }
                },
                "infra": {
                    "redis": {
                        "topology": "cluster",
                    },
                },
            },
            sort_keys=False,
        )
    )

    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _NoopSecretsManager())
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))
    settings = sdk_config.Settings()
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)

    assert sdk_config.get_plain("storage.workspace.type") == "git"
    assert sdk_config.read_plain("a:frontend.routes_prefix") == "/platform"
    assert sdk_config.get_plain("secrets.provider") == "secrets-service"
    assert settings.SECRETS_PROVIDER == "secrets-service"
    assert settings.SECRETS_URL == "http://kdcube-secrets:7777"
    assert settings.SECRETS_SERVICE_BACKEND == "host-vault"
    assert build_secrets_manager_config(settings).provider == "secrets-service"
    assert settings.STORAGE_PATH == "s3://example/kdcube"
    assert settings.BUNDLE_STORAGE_URL == "s3://example/bundles"
    assert settings.REACT_WORKSPACE_IMPLEMENTATION == "git"
    assert settings.plain("storage.workspace.repo") == "https://example.com/workspace.git"
    assert settings.REACT_WORKSPACE_GIT_REPO == "https://example.com/workspace.git"
    assert settings.AI_REACT_CONTEXT_MAX_TOKENS == 70000
    assert settings.AI_REACT_READ_VISIBLE_MAX_TEXT_SYMBOLS == 32000
    assert settings.AI_REACT_READ_VISIBLE_MAX_TOKENS == 9000
    assert settings.AI_REACT_READ_VISIBLE_MAX_BYTES == 123456
    assert settings.AI_REACT_READ_VISIBLE_CONTEXT_FRACTION == 0.12
    assert settings.AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TEXT_SYMBOLS == 64000
    assert settings.AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_TOKENS == 16000
    assert settings.AI_REACT_KNOWLEDGE_READ_VISIBLE_MAX_BYTES == 234567
    assert settings.AI_REACT_EXEC_TEXT_PREVIEW_MAX_SYMBOLS == 6000
    assert settings.AI_REACT_TOOL_RESULT_PREVIEW_MAX_TEXT_SYMBOLS == 7000
    assert settings.AI_REACT_CACHE_KEEP_RECENT_TURNS == 4
    assert settings.AI_REACT_CACHE_KEEP_RECENT_INTACT_TURNS == 1
    assert settings.AI_REACT_WORKING_SUMMARY_ENABLED is True
    assert settings.AI_REACT_PRUNED_TURN_SUMMARY_MODE == "working_summary"
    assert settings.CLAUDE_CODE_SESSION_STORE_IMPLEMENTATION == "git"
    assert settings.CLAUDE_CODE_SESSION_GIT_REPO == "https://example.com/sessions.git"
    assert settings.REDIS_TOPOLOGY == "cluster"
    assert settings.AUTH.SESSIONS.AUTHORITY.BACKEND == "postgresql"
    assert (
        settings.AUTH.SESSIONS.AUTHORITY.GENERATION_ID
        == "durable-authority-v1"
    )
    assert settings.AUTH.SESSIONS.PLATFORM.BACKEND == "authority"


@pytest.mark.asyncio
async def test_settings_infers_descriptor_root_from_explicit_assembly_path(monkeypatch, tmp_path):
    for key in (
        "PLATFORM_DESCRIPTORS_DIR",
        "GLOBAL_SECRETS_YAML",
        "BUNDLE_SECRETS_YAML",
        "BRAVE_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    assembly_path = tmp_path / "assembly.yaml"
    secrets_path = tmp_path / "secrets.yaml"
    assembly_path.write_text(
        yaml.safe_dump({"secrets": {"provider": "secrets-file"}}, sort_keys=False),
        encoding="utf-8",
    )
    secrets_path.write_text(
        yaml.safe_dump(
            {
                "secrets": {
                    "platform": {
                        "services": {"brave": {"api_key": "brave-secret"}}
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))
    settings = sdk_config.Settings()
    exported = sdk_config.export_managed_env(settings=settings)

    assert settings.PLATFORM_DESCRIPTORS_DIR == str(tmp_path)
    assert settings.GLOBAL_SECRETS_YAML == secrets_path.resolve().as_uri()
    assert settings.BRAVE_API_KEY is None
    sdk_config.get_settings.cache_clear()
    assert await sdk_config.get_secret("platform.services.brave.api_key") == "brave-secret"
    assert exported["PLATFORM_DESCRIPTORS_DIR"] == str(tmp_path)
    assert exported["GLOBAL_SECRETS_YAML"] == secrets_path.resolve().as_uri()


def test_get_plain_reads_bundles_namespace(monkeypatch, tmp_path):
    bundles_path = tmp_path / "bundles.yaml"
    bundles_path.write_text(
        yaml.safe_dump(
            {
                "default_bundle_id": "demo.bundle@1.0.0",
                "bundles": {
                    "demo.bundle@1.0.0": {
                        "name": "Demo Bundle",
                        "widgets": [{"alias": "chat", "icon": "sparkles"}],
                    }
                },
            },
            sort_keys=False,
        )
    )

    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _NoopSecretsManager())
    monkeypatch.setenv("BUNDLES_YAML_DESCRIPTOR_PATH", str(bundles_path))
    settings = sdk_config.Settings()
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)

    assert sdk_config.get_plain("b:default_bundle_id") == "demo.bundle@1.0.0"
    assert settings.plain("b:bundles.demo.bundle@1.0.0.name") == "Demo Bundle"
    assert settings.plain("b:bundles.demo.bundle@1.0.0.widgets.0.alias") == "chat"


def test_settings_reads_cognito_from_connection_hub_bundle_items(monkeypatch, tmp_path):
    for key in (
        "AUTH_PROVIDER",
        "AUTH_COGNITO_PROVIDERS_JSON",
        "COGNITO_REGION",
        "COGNITO_USER_POOL_ID",
        "COGNITO_APP_CLIENT_ID",
        "COGNITO_SERVICE_CLIENT_ID",
        "ID_TOKEN_HEADER_NAME",
        "AUTH_TOKEN_COOKIE_NAME",
        "ID_TOKEN_COOKIE_NAME",
        "MASQUERADED_TOKEN_COOKIE_NAME",
        "JWKS_CACHE_TTL_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)

    assembly_path = tmp_path / "assembly.yaml"
    bundles_path = tmp_path / "bundles.yaml"
    assembly_path.write_text(
        yaml.safe_dump(
            {
                "auth": {
                    "type": "cognito",
                    "connection_hub": {
                        "bundle_id": "connection-hub@1-0",
                        "authority_id": "kdcube.platform",
                        "provider_id": "cognito",
                    },
                },
            },
            sort_keys=False,
        )
    )
    bundles_path.write_text(
        yaml.safe_dump(
            {
                "bundles": {
                    "items": [
                        {
                            "id": "connection-hub@1-0",
                            "config": {
                                "authority_registry": {
                                    "authorities": {
                                        "kdcube.platform": {
                                            "platform": True,
                                            "providers": {
                                                "cognito": {
                                                    "type": "multi_cognito",
                                                    "authenticator": {
                                                        "type": "cognito_id_token",
                                                        "id_token_header_name": "X-Test-ID",
                                                        "region": "eu-west-1",
                                                        "user_pool_id": "pool-primary",
                                                        "app_client_id": "client-primary",
                                                        "service_client_id": "service-client",
                                                        "jwks_cache_ttl_seconds": 123,
                                                        "cookie": {
                                                            "auth_token_cookie_name": "__Secure-AUTH",
                                                            "id_token_cookie_name": "__Secure-ID",
                                                            "masqueraded_token_cookie_name": "__Secure-MASK",
                                                        },
                                                        "trusted_providers": [
                                                            {
                                                                "alias": "primary",
                                                                "region": "eu-west-1",
                                                                "user_pool_id": "pool-primary",
                                                                "app_client_id": "client-primary",
                                                            },
                                                            {
                                                                "alias": "peer",
                                                                "region": "eu-west-1",
                                                                "user_pool_id": "pool-peer",
                                                                "app_client_id": "client-peer",
                                                            },
                                                        ],
                                                    },
                                                }
                                            },
                                        }
                                    }
                                }
                            },
                        }
                    ]
                }
            },
            sort_keys=False,
        )
    )

    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _NoopSecretsManager())
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))
    monkeypatch.setenv("BUNDLES_YAML_DESCRIPTOR_PATH", str(bundles_path))

    settings = sdk_config.Settings()

    assert settings.AUTH_PROVIDER == "multi-cognito"
    assert settings.AUTH.COGNITO_REGION == "eu-west-1"
    assert settings.AUTH.COGNITO_USER_POOL_ID == "pool-primary"
    assert settings.AUTH.COGNITO_APP_CLIENT_ID == "client-primary"
    assert settings.AUTH.COGNITO_SERVICE_CLIENT_ID == "service-client"
    assert settings.AUTH.ID_TOKEN_HEADER_NAME == "X-Test-ID"
    assert settings.AUTH.AUTH_TOKEN_COOKIE_NAME == "__Secure-AUTH"
    assert settings.AUTH.ID_TOKEN_COOKIE_NAME == "__Secure-ID"
    assert settings.AUTH.MASQUERADED_TOKEN_COOKIE_NAME == "__Secure-MASK"
    assert settings.AUTH.JWKS_CACHE_TTL_SECONDS == 123
    assert [row.alias for row in settings.AUTH.COGNITO_TRUSTED_PROVIDERS] == ["primary", "peer"]


def test_settings_reads_bundle_login_transport_from_connection_hub(monkeypatch, tmp_path):
    for key in (
        "AUTH_PROVIDER",
        "AUTH_TOKEN_COOKIE_NAME",
        "ID_TOKEN_COOKIE_NAME",
        "MASQUERADED_TOKEN_COOKIE_NAME",
    ):
        monkeypatch.delenv(key, raising=False)

    assembly_path = tmp_path / "assembly.yaml"
    bundles_path = tmp_path / "bundles.yaml"
    assembly_path.write_text(
        yaml.safe_dump(
            {
                "auth": {
                    "type": "bundle",
                    "connection_hub": {
                        "bundle_id": "connection-hub@1-0",
                        "authority_id": "kdcube.platform",
                        "provider_id": "workspace_google_session",
                    },
                },
            },
            sort_keys=False,
        )
    )
    bundles_path.write_text(
        yaml.safe_dump(
            {
                "bundles": {
                    "items": [
                        {
                            "id": "connection-hub@1-0",
                            "config": {
                                "authority_registry": {
                                    "authorities": {
                                        "kdcube.platform": {
                                            "platform": True,
                                            "providers": {
                                                "workspace_google_session": {
                                                    "type": "bundle",
                                                    "input": {
                                                        "authenticator_ref": {
                                                            "bundle_id": "identity-app@1-0",
                                                            "authority_id": "google.accounts",
                                                            "provider_id": "google_oidc",
                                                        }
                                                    },
                                                    "issuer": {
                                                        "type": "kdcube_session_token",
                                                        "cookie": {
                                                            "auth_token_cookie_name": "__Secure-AUTH",
                                                            "id_token_cookie_name": "__Secure-ID",
                                                            "masqueraded_token_cookie_name": "__Secure-MASK",
                                                        },
                                                    },
                                                }
                                            },
                                        }
                                    }
                                }
                            },
                        },
                        {
                            "id": "identity-app@1-0",
                            "config": {
                                "authority_registry": {
                                    "authorities": {
                                        "google.accounts": {
                                            "providers": {
                                                "google_oidc": {
                                                    "type": "google",
                                                    "authenticator": {
                                                        "client_id": "google-client-id"
                                                    },
                                                }
                                            }
                                        }
                                    }
                                }
                            },
                        },
                    ]
                }
            },
            sort_keys=False,
        )
    )

    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _NoopSecretsManager())
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))
    monkeypatch.setenv("BUNDLES_YAML_DESCRIPTOR_PATH", str(bundles_path))

    settings = sdk_config.Settings()

    assert settings.AUTH_PROVIDER == "bundle"
    assert settings.AUTH.AUTH_TOKEN_COOKIE_NAME == "__Secure-AUTH"
    assert settings.AUTH.ID_TOKEN_COOKIE_NAME == "__Secure-ID"
    assert settings.AUTH.MASQUERADED_TOKEN_COOKIE_NAME == "__Secure-MASK"
    platform = settings.connection_hub_platform_auth_config()
    assert platform["authority_id"] == "kdcube.platform"
    assert platform["provider_id"] == "workspace_google_session"
    assert platform["provider_type"] == "bundle"
    assert platform["login_authenticator"]["authority_id"] == (
        "google.accounts"
    )
    assert platform["login_authenticator"]["provider_id"] == "google_oidc"
    assert platform["login_authenticator"]["provider"]["authenticator"] == {
        "client_id": "google-client-id"
    }


@pytest.mark.parametrize(
    ("field", "value"),
    (("type", "bundle-session"), ("idp", "session")),
)
def test_settings_rejects_retired_bundle_login_spelling(
    monkeypatch, tmp_path, field, value
):
    monkeypatch.delenv("AUTH_PROVIDER", raising=False)
    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text(
        yaml.safe_dump({"auth": {field: value}}, sort_keys=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        sdk_config,
        "get_secrets_manager",
        lambda _settings: _NoopSecretsManager(),
    )
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))

    with pytest.raises(ValueError, match="use `bundle`"):
        sdk_config.Settings()


def test_get_plain_returns_default_when_path_missing(monkeypatch, tmp_path):
    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text(yaml.safe_dump({"storage": {"workspace": {"type": "custom"}}}, sort_keys=False))

    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _NoopSecretsManager())
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))
    settings = sdk_config.Settings()
    monkeypatch.setattr(sdk_config, "get_settings", lambda: settings)

    assert sdk_config.get_plain("storage.workspace.repo", default="none") == "none"


def test_settings_auth_provider_reads_auth_idp_from_assembly(monkeypatch, tmp_path):
    monkeypatch.delenv("AUTH_PROVIDER", raising=False)
    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text(
        yaml.safe_dump(
            {
                "auth": {
                    "type": "delegated",
                    "idp": "simple",
                },
            },
            sort_keys=False,
        )
    )

    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _NoopSecretsManager())
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))

    settings = sdk_config.Settings()

    assert settings.AUTH_PROVIDER == "simple"


def test_settings_auth_provider_falls_back_to_legacy_auth_type(monkeypatch, tmp_path):
    monkeypatch.delenv("AUTH_PROVIDER", raising=False)
    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text(
        yaml.safe_dump(
            {
                "auth": {
                    "type": "delegated",
                },
            },
            sort_keys=False,
        )
    )

    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _NoopSecretsManager())
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))

    settings = sdk_config.Settings()

    assert settings.AUTH_PROVIDER == "cognito"


def test_settings_reads_metrics_service_config_from_assembly(monkeypatch, tmp_path):
    for key in (
        "METRICS_PORT",
        "METRICS_MODE",
        "METRICS_REQUEST_TIMEOUT_SEC",
        "METRICS_ENABLE_PG_POOL",
        "METRICS_INGRESS_BASE_URL",
        "METRICS_PROC_BASE_URL",
        "METRICS_AUTH_HEADER_NAME",
        "METRICS_AUTH_HEADER_VALUE",
        "METRICS_HEADERS_JSON",
        "METRICS_SCHEDULER_ENABLED",
        "METRICS_EXPORT_INTERVAL_SEC",
        "METRICS_EXPORT_ON_START",
        "METRICS_RUN_ONCE",
        "METRICS_MAPPING_JSON",
        "METRICS_EXPORT_CLOUDWATCH",
        "METRICS_CLOUDWATCH_NAMESPACE",
        "METRICS_CLOUDWATCH_REGION",
        "METRICS_CLOUDWATCH_DIMENSIONS_JSON",
        "METRICS_EXPORT_PROMETHEUS_PUSH",
        "METRICS_PROM_PUSHGATEWAY_URL",
        "METRICS_PROM_JOB_NAME",
        "METRICS_PROM_GROUPING_LABELS_JSON",
        "METRICS_PROM_SCRAPE_TTL_SEC",
        "LOG_LEVEL",
        "LOG_MAX_MB",
        "LOG_BACKUP_COUNT",
        "LOG_DIR",
        "LOG_FILE_PREFIX",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GATEWAY_COMPONENT", "proc")

    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text(
        yaml.safe_dump(
            {
                "ports": {"metrics": "9191"},
                "platform": {
                    "services": {
                        "metrics": {
                            "log": {
                                "log_level": "DEBUG",
                                "log_max_mb": 42,
                                "log_backup_count": 7,
                                "log_dir": "/var/log/kdcube-metrics",
                                "log_file_prefix": "metrics-service",
                            },
                            "service": {
                                "metrics_mode": "proxy",
                                "metrics_request_timeout_sec": 9.5,
                                "metrics_enable_pg_pool": True,
                            },
                            "proxy": {
                                "metrics_ingress_base_url": "http://ingress:8010",
                                "metrics_proc_base_url": "http://proc:8020",
                                "metrics_auth_header_name": "Authorization",
                                "metrics_auth_header_value": "Bearer demo",
                                "metrics_headers_json": '{"X-Scope":"metrics"}',
                            },
                            "export": {
                                "scheduler_enabled": True,
                                "export_interval_sec": 12,
                                "export_on_start": False,
                                "run_once": True,
                                "mapping_json": '{"proc.queue.total":{"name":"ProcQueueTotal"}}',
                                "cloudwatch": {
                                    "enabled": True,
                                    "namespace": "Demo/Metrics",
                                    "region": "eu-west-1",
                                    "dimensions_json": '{"env":"dev"}',
                                    "also_regions": ["us-east-1", " us-east-1 ", ""],
                                },
                                "prometheus": {
                                    "push_enabled": True,
                                    "pushgateway_url": "http://pushgateway:9091",
                                    "job_name": "demo_metrics",
                                    "grouping_labels_json": '{"tenant":"demo"}',
                                    "scrape_ttl_sec": 17,
                                },
                                "service_up": {"min_ingress_processes": 1, "min_proc_processes": 2},
                            },
                        }
                    }
                },
            },
            sort_keys=False,
        )
    )

    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _NoopSecretsManager())
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly_path))

    settings = sdk_config.Settings()

    assert settings.METRICS_PORT == 9191
    metrics = settings.PLATFORM.METRICS
    assert metrics.LOG.LOG_LEVEL == "DEBUG"
    assert metrics.LOG.LOG_MAX_MB == 42
    assert metrics.LOG.LOG_BACKUP_COUNT == 7
    assert metrics.LOG.LOG_DIR == "/var/log/kdcube-metrics"
    assert metrics.LOG.LOG_FILE_PREFIX == "metrics-service"
    assert metrics.SERVICE.METRICS_MODE == "proxy"
    assert metrics.SERVICE.METRICS_REQUEST_TIMEOUT_SEC == 9.5
    assert metrics.SERVICE.METRICS_ENABLE_PG_POOL is True
    assert metrics.PROXY.METRICS_INGRESS_BASE_URL == "http://ingress:8010"
    assert metrics.PROXY.METRICS_PROC_BASE_URL == "http://proc:8020"
    assert metrics.PROXY.METRICS_AUTH_HEADER_NAME == "Authorization"
    assert metrics.PROXY.METRICS_AUTH_HEADER_VALUE == "Bearer demo"
    assert metrics.PROXY.METRICS_HEADERS_JSON == '{"X-Scope":"metrics"}'
    assert metrics.EXPORT.METRICS_SCHEDULER_ENABLED is True
    assert metrics.EXPORT.METRICS_EXPORT_INTERVAL_SEC == 12
    assert metrics.EXPORT.METRICS_EXPORT_ON_START is False
    assert metrics.EXPORT.METRICS_RUN_ONCE is True
    assert metrics.EXPORT.METRICS_MAPPING_JSON == '{"proc.queue.total":{"name":"ProcQueueTotal"}}'
    assert metrics.EXPORT.CLOUDWATCH.METRICS_EXPORT_CLOUDWATCH is True
    assert metrics.EXPORT.CLOUDWATCH.METRICS_CLOUDWATCH_NAMESPACE == "Demo/Metrics"
    assert metrics.EXPORT.CLOUDWATCH.METRICS_CLOUDWATCH_REGION == "eu-west-1"
    assert metrics.EXPORT.CLOUDWATCH.METRICS_CLOUDWATCH_DIMENSIONS_JSON == '{"env":"dev"}'
    assert metrics.EXPORT.PROMETHEUS.METRICS_EXPORT_PROMETHEUS_PUSH is True
    assert metrics.EXPORT.PROMETHEUS.METRICS_PROM_PUSHGATEWAY_URL == "http://pushgateway:9091"
    assert metrics.EXPORT.PROMETHEUS.METRICS_PROM_JOB_NAME == "demo_metrics"
    assert metrics.EXPORT.PROMETHEUS.METRICS_PROM_GROUPING_LABELS_JSON == '{"tenant":"demo"}'
    assert metrics.EXPORT.PROMETHEUS.METRICS_PROM_SCRAPE_TTL_SEC == 17
    assert metrics.EXPORT.CLOUDWATCH.ALSO_REGIONS == ["us-east-1"]
    assert metrics.EXPORT.SERVICE_UP.MIN_INGRESS_PROCESSES == 1
    assert metrics.EXPORT.SERVICE_UP.MIN_PROC_PROCESSES == 2


def test_export_managed_env_includes_fargate_settings_from_assembly(monkeypatch, tmp_path):
    assembly_path = tmp_path / "assembly.yaml"
    assembly_path.write_text(
        yaml.safe_dump(
            {
                "secrets": {
                    "provider": "secrets-file",
                    "aws_sm_prefix": "kdcube/demo/project",
                },
                "platform": {
                    "services": {
                        "proc": {
                            "exec": {
                                "fargate": {
                                    "enabled": True,
                                    "cluster": "demo-cluster",
                                    "task_definition": "demo-exec",
                                    "container_name": "exec",
                                    "subnets": ["subnet-a", "subnet-b"],
                                    "security_groups": ["sg-a"],
                                    "assign_public_ip": "DISABLED",
                                    "platform_version": "1.4.0",
                                }
                            }
                        }
                    }
                }
            },
            sort_keys=False,
        )
    )

    monkeypatch.setattr(sdk_config, "get_secrets_manager", lambda _settings: _NoopSecretsManager())
    monkeypatch.setenv("PLATFORM_DESCRIPTORS_DIR", str(tmp_path))
    settings = sdk_config.Settings()

    exported = sdk_config.export_managed_env(settings=settings)

    assert exported["PLATFORM_DESCRIPTORS_DIR"] == str(tmp_path)
    assert exported["SECRETS_PROVIDER"] == "secrets-file"
    assert exported["SECRETS_AWS_SM_PREFIX"] == "kdcube/demo/project"
    assert exported["SECRETS_SM_PREFIX"] == "kdcube/demo/project"
    assert exported["FARGATE_EXEC_ENABLED"] == "1"
    assert exported["FARGATE_CLUSTER"] == "demo-cluster"
    assert exported["FARGATE_TASK_DEFINITION"] == "demo-exec"
    assert exported["FARGATE_CONTAINER_NAME"] == "exec"
    assert exported["FARGATE_SUBNETS"] == "subnet-a,subnet-b"
    assert exported["FARGATE_SECURITY_GROUPS"] == "sg-a"
    assert exported["FARGATE_ASSIGN_PUBLIC_IP"] == "DISABLED"
    assert exported["FARGATE_PLATFORM_VERSION"] == "1.4.0"


@pytest.mark.parametrize('configured', [True, False])
def test_redis_pool_waits_and_health_reserve_are_descriptor_owned(monkeypatch, tmp_path, configured):
    assembly = tmp_path / 'assembly.yaml'
    policy = {
        'redis_pool_wait_timeout_sec': 1.5,
        'redis_health_pool_wait_timeout_sec': 0.1,
        'redis_health_pool_max_connections': 3,
    } if configured else {}
    assembly.write_text(yaml.safe_dump({'platform': {'services': {'ingress': {'service': policy}}}}))
    monkeypatch.setenv('ASSEMBLY_YAML_DESCRIPTOR_PATH', str(assembly))
    monkeypatch.setenv('GATEWAY_COMPONENT', 'ingress')
    monkeypatch.setenv('REDIS_POOL_WAIT_TIMEOUT_SEC', '99')
    monkeypatch.setenv('REDIS_HEALTH_POOL_WAIT_TIMEOUT_SEC', '99')
    monkeypatch.setenv('REDIS_HEALTH_POOL_MAX_CONNECTIONS', '99')
    service = sdk_config.Settings().PLATFORM.SERVICE
    assert service.REDIS_POOL_WAIT_TIMEOUT_SEC == (1.5 if configured else 5.0)
    assert service.REDIS_HEALTH_POOL_WAIT_TIMEOUT_SEC == (0.1 if configured else 0.25)
    assert service.REDIS_HEALTH_POOL_MAX_CONNECTIONS == (3 if configured else 2)


@pytest.mark.parametrize('field,value', [
    ('REDIS_POOL_WAIT_TIMEOUT_SEC', 0), ('REDIS_POOL_WAIT_TIMEOUT_SEC', float('inf')),
    ('REDIS_HEALTH_POOL_WAIT_TIMEOUT_SEC', -1), ('REDIS_HEALTH_POOL_WAIT_TIMEOUT_SEC', float('nan')),
    ('REDIS_HEALTH_POOL_WAIT_TIMEOUT_SEC', 2.0), ('REDIS_HEALTH_POOL_WAIT_TIMEOUT_SEC', 3.0),
    ('REDIS_HEALTH_POOL_MAX_CONNECTIONS', 0),
])
def test_invalid_redis_pool_policy_is_rejected(field, value):
    from kdcube_ai_app.apps.chat.sdk.config_scopes import ServiceConfig

    with pytest.raises(ValueError):
        ServiceConfig(**{field: value})


@pytest.mark.parametrize(
    ("av", "expected", "error"),
    [
        ({}, (None, None), None),
        (
            {"app_av_timeout_s": 30, "chat_attachment_scan": {
                "on_unchecked": "refuse", "by_bundle": {"bundle.demo": "accept_and_mark"},
            }},
            ("accept_and_mark", "refuse"),
            None,
        ),
        ({"chat_attachment_scan": []}, None, "CHAT_ATTACHMENT_SCAN"),
        ({"chat_attachment_scan": {"on_unchecked": "allow"}}, None, "on_unchecked"),
        (
            {"app_av_timeout_s": 0, "chat_attachment_scan": {"on_unchecked": "refuse"}},
            None,
            "finite, positive timeout",
        ),
    ],
)
def test_chat_attachment_scan_policy_is_read_from_ingress_descriptor(monkeypatch, tmp_path, av, expected, error):
    assembly = tmp_path / "assembly.yaml"
    assembly.write_text(yaml.safe_dump({"platform": {"services": {"ingress": {"av": av}}}}), encoding="utf-8")
    monkeypatch.setenv("ASSEMBLY_YAML_DESCRIPTOR_PATH", str(assembly))
    monkeypatch.setenv("GATEWAY_COMPONENT", "ingress")
    monkeypatch.delenv("APP_AV_TIMEOUT_S", raising=False)

    if error:
        with pytest.raises(ValueError, match=error):
            sdk_config.Settings()
        return

    config = sdk_config.Settings().PLATFORM.HOSTED_SERVICES.AV
    policy = config.CHAT_ATTACHMENT_SCAN
    assert (policy.policy_for("bundle.demo"), policy.policy_for("bundle.other")) == expected
    assert config.APP_AV_TIMEOUT_S == av.get("app_av_timeout_s", 3.0)
