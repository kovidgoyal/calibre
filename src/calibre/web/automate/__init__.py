# The name of the plugin attribute saying that a metadata source or store uses
# the shared browser, and its name from before the browser was renamed from
# Camoufox to Camoucat, which plugins written before then use
USES_WORKER_ATTRS = ('uses_camoucat_worker', 'uses_camoufox_worker')


def uses_camoucat_worker(plugin: object) -> bool:
    """Whether the metadata source or store plugin uses the shared Camoucat
    browser. Either name of the attribute saying so is honoured, as set by the
    plugin itself or the most derived of its classes that sets either, so that
    a plugin can override what a class it inherits from says using either name."""
    for namespace in (getattr(plugin, '__dict__', {}), *(vars(cls) for cls in type(plugin).__mro__)):
        values = [namespace[name] for name in USES_WORKER_ATTRS if name in namespace]
        if values:
            return any(map(bool, values))
    return False
