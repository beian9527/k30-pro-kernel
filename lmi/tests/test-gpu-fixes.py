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
static int drm_atomic_commit(struct drm_atomic_commit *s) { assert(0); return 0; }
static void cancel_delayed_work_sync(struct delayed_work *w) {
    if (w == &current->esd_recover_work) {
        sem_post(&draining); assert(!pthread_join(worker, NULL));
    }
}
static int ams667uu01_esd_commit(struct ams667uu01 *ctx, struct drm_connector *c, struct drm_modeset_acquire_ctx *a) {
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


    def test_fence_deadline_and_rollback(self):
        path = "drivers/gpu/drm/drm_atomic_helper.c"
        source = (ROOT / path).read_text()
        start = source.index('struct drm_atomic_helper_fence_wait {')
        wait_struct = source[start:source.index('};', start) + 2]
        shim = r"""
#include <assert.h>
#include <stdbool.h>
#include <errno.h>
#include <stdio.h>
#include <string.h>
#define EXPORT_SYMBOL(x)
#define EXPORT_SYMBOL_GPL(x)
#define min(a,b) ((a) < (b) ? (a) : (b))
#define msecs_to_jiffies(x) (x##UL)
#define time_after_eq(a,b) ((long)((a) - (b)) >= 0)
#define INIT_WORK(w, f) ((void)(w), (void)(f))
struct drm_device;
struct drm_atomic_commit;
static int drm_atomic_helper_commit(struct drm_device *, struct drm_atomic_commit *, bool);
struct drm_plane_state;
struct drm_plane;
struct drm_plane_helper_funcs {
    void (*end_fb_access)(struct drm_plane *, struct drm_plane_state *);
    void (*cleanup_fb)(struct drm_plane *, struct drm_plane_state *);
};
struct drm_plane { const struct drm_plane_helper_funcs *helper_private; };
struct fence { unsigned long signal_at; int refs, error; };
struct drm_plane_state { struct fence *fence; int pins; };
struct drm_mode_config_funcs { int (*atomic_commit)(struct drm_device *, struct drm_atomic_commit *, bool); };
struct drm_device { struct { const struct drm_mode_config_funcs *funcs; } mode_config; };
struct drm_atomic_commit {
    struct drm_device *dev; bool async_update; int commit_work, refs;
    struct drm_plane planes[2]; struct drm_plane_state states[2];
};
#define for_each_new_plane_in_state(s,p,ps,i) \
    for (i=0; i<2 && (p=&(s)->planes[i], ps=&(s)->states[i], (void)p, true); i++)
static unsigned long jiffies, cancel_at;
static int swaps, tails, unpins, ended, swap_error, normal_waits;
static void *system_dfl_wq;
static void cleanup(struct drm_plane *p, struct drm_plane_state *s) { assert(s->pins == 1); s->pins--; unpins++; }
static void end_access(struct drm_plane *p, struct drm_plane_state *s) { ended++; }
static const struct drm_plane_helper_funcs plane_funcs = {end_access, cleanup};
static void set_fence_deadline(struct drm_device *d, struct drm_atomic_commit *s) { }
static void dma_fence_put(struct fence *f) { assert(f->refs > 1); f->refs--; }
static long dma_fence_wait_timeout(struct fence *f, bool intr, unsigned long timeout) {
    assert(intr && timeout > 0 && timeout <= 20);
    if (f->error) return f->error;
    if (f->signal_at <= jiffies) return 1;
    if (f->signal_at <= jiffies + timeout) { jiffies = f->signal_at; return 1; }
    jiffies += timeout; return 0;
}
static bool cancelled(void *data) { return cancel_at && jiffies >= cancel_at; }
static int drm_atomic_helper_prepare_planes(struct drm_device *d, struct drm_atomic_commit *s) {
    for (int i=0;i<2;i++) { s->states[i].pins++; s->states[i].fence->refs++; } return 0;
}
static void drm_atomic_helper_unprepare_planes(struct drm_device *, struct drm_atomic_commit *);
static int drm_atomic_helper_setup_commit(struct drm_atomic_commit *s, bool nonblock) { return 0; }
static int drm_atomic_check_only(struct drm_atomic_commit *s) { return 0; }
static int drm_atomic_helper_wait_for_fences(struct drm_device *d, struct drm_atomic_commit *s, bool pre) {
    normal_waits++;
    for (int i=0;i<2;i++) { dma_fence_put(s->states[i].fence); s->states[i].fence = NULL; } return 0;
}
static int drm_atomic_helper_swap_state(struct drm_atomic_commit *s, bool stall) { if (swap_error) return swap_error; swaps++; return 0; }
static void drm_atomic_commit_get(struct drm_atomic_commit *s) { s->refs++; }
static void commit_tail(struct drm_atomic_commit *s) { tails++; drm_atomic_helper_unprepare_planes(s->dev,s); s->refs--; }
static void commit_work(void) { }
static void queue_work(void *q, int *w) { assert(0); }
static void drm_atomic_helper_async_commit(struct drm_device *d, struct drm_atomic_commit *s) { assert(0); }
"""
        names = ['drm_atomic_helper_wait_for_fences_timeout', 'drm_atomic_helper_commit_internal']
        funcs = '\n'.join(core.function(path, n) for n in names)
        funcs += core.function(path, 'drm_atomic_helper_unprepare_planes', linkage='void ').replace('void drm_atomic_helper_unprepare_planes', 'static void drm_atomic_helper_unprepare_planes')
        funcs += core.function(path, 'drm_atomic_helper_commit', linkage='int ').replace('int drm_atomic_helper_commit(', 'static int drm_atomic_helper_commit(')
        funcs += core.function(path, 'drm_atomic_helper_commit_with_fence_timeout', linkage='int ')
        main = r"""
static void init(struct drm_atomic_commit *s, struct drm_device *d, struct fence f[2]) {
    memset(s,0,sizeof(*s)); s->dev=d; s->refs=1;
    for(int i=0;i<2;i++) { f[i]=(struct fence){.signal_at=10000,.refs=1}; s->states[i].fence=&f[i]; s->planes[i].helper_private=&plane_funcs; }
    jiffies=0; cancel_at=0; swaps=tails=unpins=ended=swap_error=normal_waits=0;
}
static void release(struct drm_atomic_commit *s, struct fence f[2]) {
    for(int i=0;i<2;i++) { if(s->states[i].fence) { dma_fence_put(s->states[i].fence); s->states[i].fence=NULL; } assert(f[i].refs==1 && s->states[i].pins==0); }
    assert(s->refs==1 && unpins==2 && ended==2);
}
int main(void) {
    const struct drm_mode_config_funcs funcs={drm_atomic_helper_commit};
    struct drm_device d={.mode_config={&funcs}}; struct drm_atomic_commit s; struct fence f[2];
    init(&s,&d,f); f[0].signal_at=60;
    assert(drm_atomic_helper_commit_with_fence_timeout(&s,100,cancelled,NULL)==-ETIMEDOUT);
    assert(jiffies==100 && !swaps && !tails); release(&s,f);
    init(&s,&d,f); cancel_at=25;
    assert(drm_atomic_helper_commit_with_fence_timeout(&s,100,cancelled,NULL)==-ECANCELED);
    assert(jiffies==40 && !swaps); release(&s,f);
    init(&s,&d,f); f[0].error=-EINTR;
    assert(drm_atomic_helper_commit_with_fence_timeout(&s,100,cancelled,NULL)==-EINTR);
    assert(!swaps); release(&s,f);
    init(&s,&d,f); f[0].signal_at=f[1].signal_at=0; swap_error=-EDEADLK;
    assert(drm_atomic_helper_commit_with_fence_timeout(&s,100,cancelled,NULL)==-EDEADLK);
    assert(!swaps); release(&s,f);
    init(&s,&d,f); f[0].signal_at=f[1].signal_at=0;
    assert(!drm_atomic_helper_commit_with_fence_timeout(&s,100,cancelled,NULL));
    assert(swaps==1 && tails==1 && !normal_waits); release(&s,f);
    init(&s,&d,f); assert(!drm_atomic_helper_commit(&d,&s,false));
    assert(normal_waits==1 && swaps==1 && tails==1); release(&s,f);
    puts("P2-2: aggregate fence deadline, 20ms cancellation, signal/deadlock rollback, pins/fence refs and normal commit PASS");
}
"""
        run_c(shim + wait_struct + funcs + main)


if __name__ == "__main__":
    unittest.main(verbosity=2)
