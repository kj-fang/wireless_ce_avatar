__all__ = ["download_driver_bp", "set_output_dir_provider"]


# Lazy so the Tkinter tool can import .core without Flask installed.
def __getattr__(name):
    if name in __all__:
        from . import download_driver_routes
        return getattr(download_driver_routes, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
