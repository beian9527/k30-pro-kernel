#!/usr/bin/env python3
"""Fault-inject real panel/KMS/regulator functions; no hardware claims."""
from pathlib import Path
import importlib.util
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PANEL = "drivers/gpu/drm/panel/panel-samsung-ams667uu01.c"
spec = importlib.util.spec_from_file_location("core", ROOT / "lmi/tests/test-core-fixes.py")
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)


def run_c(source):
    with tempfile.TemporaryDirectory(prefix="lmi-gpu-") as tmp:
        src, exe = Path(tmp) / "test.c", Path(tmp) / "test"
        src.write_text(source)
        subprocess.run(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                        "-Wno-unused-parameter", "-Wno-unused-function", "-pthread",
                        "-fsanitize=undefined", "-fno-sanitize-recover=all",
                        str(src), "-o", str(exe)], check=True)
        subprocess.run([str(exe)], check=True, timeout=15)


class GpuFixes(unittest.TestCase):
    def test_master_teardown(self):
        # Exercise the real recovery entry, IRQ gate and drain while recovery
        # is paused before KMS locks. Thread joining models cancel_work_sync.
        shim = core.COMMON.replace(
            'struct mutex { bool held; };',
            'struct mutex { bool held; pthread_mutex_t native; };').replace(
            '#include <assert.h>', '#include <assert.h>\n#include <pthread.h>\n#include <stdatomic.h>\n#include <semaphore.h>')
        shim = shim.replace('assert(!m->held); m->held = true;',
                            'pthread_mutex_lock(&m->native); m->held = true;')
        shim = shim.replace('assert(m->held); m->held = false;',
                            'assert(m->held); m->held = false; pthread_mutex_unlock(&m->native);')
        panel = core.PANEL.replace('struct drm_modeset_acquire_ctx { int unused; };', r'''
struct drm_modeset_acquire_ctx { int unused; };
struct drm_bridge { struct ams667uu01 *ctx; };
static struct ams667uu01 *bridge_to_ams667uu01(struct drm_bridge *b) { return b->ctx; }
struct drm_panel;
static int panel_puts;
static void drm_panel_put(struct drm_panel *p) { panel_puts++; }
static sem_t acquiring, resume, draining;
static pthread_t worker;
static atomic_bool detached;
static void synchronize_irq(int irq) { }
static void cancel_delayed_work_sync(struct delayed_work *w) {
    if (w == &w[0]) { /* set below by the real ctx comparison wrapper */ }
}
''')
        panel = panel.replace(r'''    assert(!current->lock.held && !current->recovering && !kms_locked);
    if (deadlocks) { deadlocks--; return -EDEADLK; }
    kms_locked = true; return 0;''', r'''
    sem_post(&acquiring); sem_wait(&resume);
    assert(!current->recovering && !kms_locked);
    kms_locked = true; return 0;''')
        panel = panel.replace("static int gpio_value = 1, modeset_error, deadlocks;", "static int gpio_value = 1;")
        start = panel.index('static void cancel_delayed_work_sync(')
        end = panel.index('\n}', start) + 2
        panel = panel[:start] + 'static void cancel_delayed_work_sync(struct delayed_work *w);' + panel[end:]
        panel += r'''
static void cancel_delayed_work_sync(struct delayed_work *w) {
    if (w == &current->esd_recover_work) {
        sem_post(&draining); assert(!pthread_join(worker, NULL));
    }
}
static int ams667uu01_esd_commit(struct drm_connector *c, struct drm_modeset_acquire_ctx *a) {
    commits++; return 0;
}
'''
        functions = '\n'.join(core.function(PANEL, n) for n in (
            'ams667uu01_esd_disarm', 'ams667uu01_esd_active'))
        functions += core.PANEL_COMMIT[:core.PANEL_COMMIT.index('static int drm_atomic_commit(')]
        functions += '\n'.join(core.function(PANEL, n) for n in (
            'ams667uu01_esd_recover', 'ams667uu01_monitor_stop',
            'ams667uu01_bridge_detach', 'ams667uu01_bridge_hpd_enable',
            'ams667uu01_bridge_destroy'))
        main = r'''
static void *recover(void *p) {
    struct ams667uu01 *c = p;
    ams667uu01_esd_recover(&c->esd_recover_work.work); return NULL;
}
static void *detach(void *p) {
    ams667uu01_bridge_detach(p); detached = true; return NULL;
}
int main(void) {
    struct drm_device dev = {0}; struct drm_crtc_state cs = {.active = true};
    struct drm_crtc crtc = {&cs}; struct drm_connector_state ns = {&crtc, 0};
    struct drm_connector conn = {&ns, &dev, 0}; struct mipi_dsi_device dsi = {0};
    struct ams667uu01 c = {.connector = &conn, .monitoring = true, .dsi = &dsi,
        .powered = true, .enabled = true, .esd_gpio = &c, .esd_armed = true,
        .lock = {.native = PTHREAD_MUTEX_INITIALIZER}};
    struct drm_bridge bridge = {&c}; pthread_t teardown;
    current = &c; sem_init(&acquiring, 0, 0); sem_init(&resume, 0, 0); sem_init(&draining, 0, 0);
    assert(!pthread_create(&worker, NULL, recover, &c)); sem_wait(&acquiring);
    assert(!pthread_create(&teardown, NULL, detach, &bridge)); sem_wait(&draining);
    assert(!atomic_load(&detached)); assert(!c.monitoring && !c.esd_armed);
    sem_post(&resume); assert(!pthread_join(teardown, NULL));
    assert(atomic_load(&detached) && !c.connector && !commits);
    assert(!dev.refs && !conn.refs && !c.recovery_requested);
    // Rebind to a new DRM instance, then suspend/resume its monitor.
    struct drm_connector next = {&ns, &dev, 0}; c.connector = &next;
    ams667uu01_bridge_hpd_enable(&bridge); assert(c.monitoring && arm_queued == 1);
    c.monitoring = false; assert(!ams667uu01_esd_active(&c));
    ams667uu01_bridge_destroy(&bridge); assert(panel_puts == 1);
    bridge.ctx = NULL; ams667uu01_bridge_destroy(&bridge); assert(panel_puts == 1);
    puts("P2-1: master detach waits for recovery, excludes new work, borrows no DRM refs; rebind/resume PASS");
}
'''
        run_c(shim + panel + functions + main)


if __name__ == "__main__":
    unittest.main(verbosity=2)
