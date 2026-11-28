def register_backend_readiness(app, container):
    from pvi_core.workflows.backend_readiness import BackendReadiness

    service = BackendReadiness(container)

    @app.get("/api/backend/readiness")
    def readiness():
        return service.report()

    @app.post("/api/backend/readiness/check")
    def verify_readiness():
        """Explicit read-only artifact/runtime verification; never inference."""
        return service.report(check_models=True)
