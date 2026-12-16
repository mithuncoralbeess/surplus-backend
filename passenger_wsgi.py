import os
import sys
import traceback

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

# Reset apps.loading if left dirty from a previous failed load attempt
try:
    from django.apps import apps
    apps.loading = False
    apps.ready = False
except Exception:
    pass

def _run_pending_migrations_on_startup():
    """
    Auto-apply any unapplied Django migrations on Passenger WSGI startup.
    Necessary for FTP-only deployments where manage.py migrate isn't invoked by CI.
    Uses a file lock to prevent concurrent workers from migrating simultaneously.
    """
    lock_file = None
    try:
        lock_dir = os.path.join(APP_DIR, "tmp")
        os.makedirs(lock_dir, exist_ok=True)
        lock_path = os.path.join(lock_dir, "migrate.lock")
        lock_file = open(lock_path, "w")
        try:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        except Exception:
            pass

        from django.conf import settings
        from django.core.management import call_command
        from django.db import connections
        from django.db.migrations.executor import MigrationExecutor

        for db_alias in ("default", "fallback"):
            if db_alias not in settings.DATABASES:
                continue
            try:
                conn = connections[db_alias]
                executor = MigrationExecutor(conn)
                targets = executor.loader.graph.leaf_nodes()
                if executor.migration_plan(targets):
                    call_command("migrate", database=db_alias, interactive=False, verbosity=0)
            except Exception:
                pass
    except Exception:
        pass
    finally:
        if lock_file is not None:
            try:
                import fcntl
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                lock_file.close()
            except Exception:
                pass


try:
    from django.core.wsgi import get_wsgi_application
    _django_app = get_wsgi_application()
    _run_pending_migrations_on_startup()

    def application(environ, start_response):
        return _django_app(environ, start_response)
except Exception:
    startup_err = traceback.format_exc()

    def application(environ, start_response):
        status = '500 Internal Server Error'
        output = ('Django Startup Error:\n\n' + startup_err).encode('utf-8')
        response_headers = [('Content-type', 'text/plain; charset=utf-8'), ('Content-Length', str(len(output)))]
        start_response(status, response_headers)
        return [output]
