"""Entry point: ``foundryproxy`` / ``python -m foundryproxy``.

    foundryproxy                    start the server (Docker: 0.0.0.0:8080 in the container;
                                    natively: BIND_ADDRESS:PORT from .env, 127.0.0.1:8080 by default)
    foundryproxy --check            validate .env settings, models.yaml and sign-in settings, then exit
    foundryproxy --env-file PATH    read settings from PATH (default: .env in the current folder)
"""

from __future__ import annotations

import argparse
import logging
import sys

from .auth import AuthConfigError, build_token_provider
from .clientauth import ClientKeys
from .config import ConfigError, ModelStore, Settings
from .envfile import load_dotenv_for_cli
from .logging import register_settings_secrets, setup_logging
from .proxy import ProxyConfig, ProxyConfigError
from .tls import TLSSetup, inject_truststore, log_network_summary

log = logging.getLogger("foundryproxy")


def check(settings: Settings) -> int:
    try:
        proxy = ProxyConfig.from_settings(settings)
        proxy.apply_to_environ()
        tls = TLSSetup.from_settings(settings)
        inject_truststore(tls.extra_ca_pem)
        log_network_summary(tls, proxy)
        store = ModelStore(settings.models_file, default_endpoint=settings.foundry_default_endpoint)
        store.load_initial()
        build_token_provider(settings)
        keys = ClientKeys.from_settings(settings)
        from .app import warn_if_exposed

        warn_if_exposed(settings)
    except (ConfigError, ProxyConfigError, AuthConfigError) as exc:
        log.error("%s", exc)
        return 2
    log.info("configuration OK: %d model(s) loaded from %s, %d client API key(s)", len(store.registry.models),
             settings.models_file, len(keys))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="foundryproxy", description="Anthropic/OpenAI API proxy for Azure AI Foundry")
    parser.add_argument("--check", action="store_true", help="validate the configuration and exit")
    parser.add_argument("--env-file", metavar="PATH",
                        help="settings file to read (default: $ENV_FILE, else .env in the current folder)")
    args = parser.parse_args(argv)
    try:
        load_dotenv_for_cli(args.env_file)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        settings = Settings()
    except Exception as exc:  # pydantic ValidationError and friends
        print(f"Configuration error in environment / .env:\n{exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)
    register_settings_secrets(settings)
    code = check(settings)
    if args.check or code:
        return code

    import uvicorn

    from .app import create_app

    host, port = settings.server_host, settings.server_port
    log.info("listening on http://%s:%d", f"[{host}]" if ":" in host else host, port)
    uvicorn.run(create_app(settings), host=host, port=port, log_level=settings.log_level,
                proxy_headers=False, server_header=False, access_log=False, log_config=None)
    return 0


if __name__ == "__main__":  # pragma: no cover - covered by the subprocess test
    raise SystemExit(main())
