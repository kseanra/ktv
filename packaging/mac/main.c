/* Karaoken.app/Contents/MacOS/Karaoken: runs the bundled Python with
 * launcher.py. A real program rather than a shell script, so that macOS shows
 * the app's own name and icon (Dock, firewall question) instead of Python's. */
#include <Python.h>
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>

static void set_path(PyConfig *config, wchar_t **field, const char *base, const char *rest) {
    char path[PATH_MAX];
    snprintf(path, sizeof path, "%s/%s", base, rest);
    PyStatus s = PyConfig_SetBytesString(config, field, path);
    if (PyStatus_Exception(s)) Py_ExitStatusException(s);
}

int main(int argc, char **argv) {
    char raw[PATH_MAX], self[PATH_MAX], resources[PATH_MAX];
    uint32_t size = sizeof raw;
    if (_NSGetExecutablePath(raw, &size) != 0 || !realpath(raw, self)) return 1;
    snprintf(resources, sizeof resources, "%s/../Resources", dirname(self));

    PyConfig config;
    PyConfig_InitIsolatedConfig(&config);   /* ignore the user's own Python setup */
    config.parse_argv = 0;
    config.write_bytecode = 0;              /* never change the signed app */
    config.install_signal_handlers = 1;
    set_path(&config, &config.home, resources, "python");
    /* sys.executable: helper processes must start Python, not another Karaoken. */
    set_path(&config, &config.executable, resources, "python/bin/python3");
    set_path(&config, &config.run_filename, resources, "karaoken/launcher.py");
    PyStatus s = PyConfig_SetBytesArgv(&config, argc, argv);
    if (!PyStatus_Exception(s)) s = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(s)) Py_ExitStatusException(s);
    return Py_RunMain();
}
