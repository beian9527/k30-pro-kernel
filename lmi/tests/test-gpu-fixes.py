#!/usr/bin/env python3
"""Fault-inject real panel/KMS/regulator functions; no hardware claims."""
from pathlib import Path
import importlib.util
import re
import subprocess
import importlib
import tempfile
import unittest

run_command = importlib.import_module("test-rest-fixes").run_command

ROOT = Path(__file__).resolve().parents[2]
PANEL = "drivers/gpu/drm/panel/panel-samsung-ams667uu01.c"
spec = importlib.util.spec_from_file_location("core", ROOT / "lmi/tests/test-core-fixes.py")
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)


def function(path, name, linkage="static "):
    source = (ROOT / path).read_text()
    match = re.search(r"^" + linkage + (r"[\w *\t\n]+?" if linkage == "static " else "") + r"\b" + re.escape(name)
                      + r"\([^;{}]*\)\s*\{", source, re.M)
    if not match:
        raise ValueError(f"function definition missing: {name}")
    start, opening = match.start(), match.end() - 1
    depth, end = 1, opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


def run_c(source):
    with tempfile.TemporaryDirectory(prefix="lmi-gpu-") as tmp:
        src, exe = Path(tmp) / "test.c", Path(tmp) / "test"
        src.write_text(source)
        run_command(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror",
                        "-Wno-unused-parameter", "-Wno-unused-function", "-pthread",
                        "-fsanitize=undefined", "-fno-sanitize-recover=all",
                        str(src), "-o", str(exe)], check=True, timeout=60)
        run_command([str(exe)], check=True, timeout=15)


def regulator_fixture():
    path = 'drivers/regulator/core.c'
    shim = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <errno.h>
#include <string.h>
static int warnings;
#define WARN(c,...) ({ bool condition = !!(c); if (condition) { warnings++; \
    fprintf(stderr, "WARN %s:%d\n", __FILE__, __LINE__); } condition; })
#define lockdep_assert_held_once(...) ((void)0)
#define rdev_err(...) ((void)0)
#define dev_err(...) ((void)0)
#define ERR_PTR(x) (x)
#define REGULATOR_CHANGE_STATUS 1
#define NOTIFY_STOP_MASK 0x8000
#define REGULATOR_EVENT_PRE_DISABLE 1
#define REGULATOR_EVENT_ABORT_DISABLE 2
#define REGULATOR_EVENT_DISABLE 3
#define REGULATOR_EVENT_ENABLE 4
#define PM_SUSPEND_ON 0
#define BIT(x) (1UL << (x))
#define AMS667UU01_NUM_SUPPLIES 2
#define usleep_range(...) ((void)0)
typedef unsigned short u16;
struct regulator;
struct regulator_dev {
unsigned use_count; struct regulator *supply, *consumer;
struct { bool always_on; } *constraints;
struct { int n_coupled; } coupling_desc;
bool hw; int fail_disable, fail_load, fail_balance, fail_enable;
int load, disables, enables;
};
struct regulator { struct regulator_dev *rdev; unsigned enable_count; int uA_load; };
static int regulator_ops_is_valid(struct regulator_dev *r, int op) { return 1; }
static int _notifier_call_chain(struct regulator_dev *r, int event, void *p) { return 0; }
static int _regulator_is_enabled(struct regulator_dev *r) { return r->hw; }
static int _regulator_do_disable(struct regulator_dev *r) {
r->disables++; if(r->fail_disable) { r->fail_disable--; return -EIO; } r->hw=false; return 0;
}
static int _regulator_do_enable(struct regulator_dev *r) {
r->enables++; if(r->fail_enable) { r->fail_enable--; return -EIO; } r->hw=true; return 0;
}
static int drms_uA_update(struct regulator_dev *r) {
r->load = r->consumer->enable_count ? r->consumer->uA_load : 0;
if (r->fail_load) { r->fail_load--; return -EIO; } return 0;
}
static int regulator_balance_voltage(struct regulator_dev *r, int state) {
if (r->fail_balance) { r->fail_balance--; return -EIO; } return 0;
}
static int _regulator_disable(struct regulator *r);
"""
    functions = '\n'.join(function(path,n) for n in (
        '_regulator_handle_consumer_enable', '_regulator_handle_consumer_disable',
        '_regulator_enable', '_regulator_disable'))
    return shim, functions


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
        functions = '\n'.join(function(PANEL, n) for n in (
            'ams667uu01_esd_disarm', 'ams667uu01_esd_active'))
        functions += core.PANEL_COMMIT[:core.PANEL_COMMIT.index('static int drm_atomic_commit(')]
        functions += '\n'.join(function(PANEL, n) for n in (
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
    struct ams667uu01 c = {.connector = &conn, .monitoring = true, .display_requested = true, .dsi = &dsi,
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
        funcs = '\n'.join(function(path, n) for n in names)
        funcs += function(path, 'drm_atomic_helper_unprepare_planes', linkage='void ').replace('void drm_atomic_helper_unprepare_planes', 'static void drm_atomic_helper_unprepare_planes')
        funcs += function(path, 'drm_atomic_helper_commit', linkage='int ').replace('int drm_atomic_helper_commit(', 'static int drm_atomic_helper_commit(')
        funcs += function(path, 'drm_atomic_helper_commit_with_fence_timeout', linkage='int ')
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


    def test_regulator_warn_oracle(self):
        shim, functions = regulator_fixture()
        main = r"""
int main(void) {
    struct regulator_dev rd = {0}; struct regulator reg = { .rdev = &rd };
    assert(_regulator_disable(&reg) == -EIO);
    assert(warnings == 1);
    fprintf(stderr, "unbalanced disable: ret=%d warnings=%d\n", -EIO, warnings);
    warnings = 0;
    rd.constraints = &(typeof(*rd.constraints)){false}; rd.consumer = &reg;
    rd.use_count = 1; rd.hw = true; reg.enable_count = 1;
    assert(!_regulator_disable(&reg)); assert(!warnings);
    return 0;
}
"""
        run_c(shim + functions + main)
        # The same zero-WARN oracle must reject a deterministic real warning.
        mutant = main.replace('assert(warnings == 1);', 'assert(!warnings);')
        with self.assertRaises(subprocess.CalledProcessError):
            run_c(shim + functions + mutant)
        print('WARN oracle: expected warning=1; zero-warning negative control rejected')

    def test_regulator_late_failure(self):
        path = 'drivers/regulator/core.c'
        shim = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdio.h>
#include <errno.h>
#include <string.h>
#define WARN(c,...) (c)
#define lockdep_assert_held_once(...) ((void)0)
#define rdev_err(...) ((void)0)
#define dev_err(...) ((void)0)
#define ERR_PTR(x) (x)
#define REGULATOR_CHANGE_STATUS 1
#define NOTIFY_STOP_MASK 0x8000
#define REGULATOR_EVENT_PRE_DISABLE 1
#define REGULATOR_EVENT_ABORT_DISABLE 2
#define REGULATOR_EVENT_DISABLE 3
#define REGULATOR_EVENT_ENABLE 4
#define PM_SUSPEND_ON 0
#define BIT(x) (1UL << (x))
#define AMS667UU01_NUM_SUPPLIES 2
#define usleep_range(...) ((void)0)
typedef unsigned short u16;
struct regulator;
struct regulator_dev {
    unsigned use_count; struct regulator *supply, *consumer;
    struct { bool always_on; } *constraints;
    struct { int n_coupled; } coupling_desc;
    bool hw; int fail_disable, fail_load, fail_balance, fail_enable;
    int load, disables, enables;
};
struct regulator { struct regulator_dev *rdev; unsigned enable_count; int uA_load; };
static int warnings;
static int regulator_ops_is_valid(struct regulator_dev *r, int op) { return 1; }
static int _notifier_call_chain(struct regulator_dev *r, int event, void *p) { return 0; }
static int _regulator_is_enabled(struct regulator_dev *r) { return r->hw; }
static int _regulator_do_disable(struct regulator_dev *r) {
    r->disables++; if(r->fail_disable) { r->fail_disable--; return -EIO; } r->hw=false; return 0;
}
static int _regulator_do_enable(struct regulator_dev *r) {
    r->enables++; if(r->fail_enable) { r->fail_enable--; return -EIO; } r->hw=true; return 0;
}
static int drms_uA_update(struct regulator_dev *r) {
    r->load = r->consumer->enable_count ? r->consumer->uA_load : 0;
    if (r->fail_load) { r->fail_load--; return -EIO; } return 0;
}
static int regulator_balance_voltage(struct regulator_dev *r, int state) {
    if (r->fail_balance) { r->fail_balance--; return -EIO; } return 0;
}
static int _regulator_disable(struct regulator *r);
"""
        functions = '\n'.join(function(path,n) for n in (
            '_regulator_handle_consumer_enable', '_regulator_handle_consumer_disable',
            '_regulator_enable', '_regulator_disable'))
        panel_shim = r"""
static int regulator_enable(struct regulator *r) { return _regulator_enable(r); }
static int regulator_disable(struct regulator *r) { return _regulator_disable(r); }
struct regulator_bulk_data { struct regulator *consumer; const char *supply; };
struct ams667uu01 { struct regulator_bulk_data *supplies; unsigned long supplies_enabled; struct { int dev; } *dsi; };
static void ams667uu01_assert_reset(struct ams667uu01 *c) { }
static void ams667uu01_hw_reset(struct ams667uu01 *c) { }
static int ams667uu01_on(struct ams667uu01 *c, u16 brightness) { return 0; }
"""
        functions += panel_shim + function(PANEL,'ams667uu01_disable_supplies') + function(PANEL,'ams667uu01_power_on')
        main = r"""
int main(void) {
    for (int fault=0; fault<6; fault++) {
        struct regulator_dev rd[3] = {0}; struct regulator regs[3];
        for(int i=0;i<3;i++) {
            rd[i].constraints = &(typeof(*rd[i].constraints)){false};
            rd[i].use_count=1; rd[i].hw=true;
            regs[i]=(struct regulator){&rd[i],1,100}; rd[i].consumer=&regs[i]; rd[i].load=100;
        }
        rd[1].supply=&regs[2];
        struct regulator_bulk_data supplies[2]={{&regs[0],"io"},{&regs[1],"ci"}};
        struct ams667uu01 panel={supplies,3,NULL};
        switch(fault) {
        case 0: rd[2].fail_disable=1; break; // child off, parent provider fails
        case 1: rd[1].fail_load=1; break; // consumer decremented, DRMS fails
        case 2: rd[1].coupling_desc.n_coupled=2; rd[1].fail_balance=1; break;
        case 3: rd[2].fail_load=1; break; // recursive late failure
        case 4: rd[1].fail_disable=1; break; // early provider failure
        case 5: rd[2].fail_disable=1; rd[1].fail_enable=1; break; // rollback hardware failure
        }
        assert(ams667uu01_disable_supplies(&panel)==-EIO && panel.supplies_enabled==3);
        for(int i=0;i<3;i++) assert(regs[i].enable_count==1 && rd[i].use_count==1 && rd[i].load==100);
        if(fault!=5) assert(rd[0].hw && rd[1].hw && rd[2].hw);
        assert(!ams667uu01_power_on(&panel,100));
        for(int i=0;i<3;i++) assert(regs[i].enable_count==1 && rd[i].use_count==1 && rd[i].hw);
        assert(!ams667uu01_disable_supplies(&panel) && !panel.supplies_enabled);
        for(int i=0;i<3;i++) assert(!regs[i].enable_count && !rd[i].use_count && !rd[i].hw);
    }
    // A shared rail's other consumer is not switched off or re-enabled.
    struct regulator_dev r={.use_count=2,.hw=true}; struct regulator c={&r,1,100};
    r.consumer=&c; r.load=100; r.fail_load=1;
    assert(_regulator_disable(&c)==-EIO && c.enable_count==1 && r.use_count==2 && r.hw);
    assert(!r.disables && !r.enables); assert(!_regulator_disable(&c) && !c.enable_count && r.use_count==1 && r.hw);
    // Nested consumer enables also preserve the exact count on failure/success.
    c.enable_count=2; r.use_count=1; r.coupling_desc.n_coupled=2; r.fail_balance=1;
    assert(_regulator_disable(&c)==-EIO && c.enable_count==2 && r.use_count==1);
    assert(!_regulator_disable(&c) && c.enable_count==1 && r.use_count==1);
    assert(!warnings);
    puts("P2-3: provider/DRMS/coupling/parent late failures, failed hardware rollback, shared and nested refs; panel re-prepare PASS");
}
"""
        run_c(shim + functions + main)


    def test_ordinary_prepare_failure(self):
        names = ['ams667uu01_assert_reset', 'ams667uu01_hw_reset',
                 'ams667uu01_disable_supplies', 'ams667uu01_power_on',
                 'ams667uu01_power_off', 'ams667uu01_esd_disarm',
                 'ams667uu01_esd_active', 'ams667uu01_prepare',
                 'ams667uu01_enable', 'ams667uu01_disable', 'ams667uu01_unprepare',
                 'ams667uu01_bl_update']
        funcs = '\n'.join(function(PANEL,n) for n in names)
        funcs += core.PANEL_COMMIT[:core.PANEL_COMMIT.index('static int drm_atomic_commit(')]
        funcs += core.PANEL_CORE
        funcs += '\n'.join(function('drivers/gpu/drm/drm_panel.c', 'drm_panel_'+n, linkage='void ')
                           for n in ('prepare','enable','disable','unprepare'))
        funcs += r"""
struct drm_bridge { struct ams667uu01 *ctx; int encoder; };
static struct drm_connector *new_connector;
static struct drm_connector *drm_atomic_get_new_connector_for_encoder(struct drm_atomic_commit *s, int e) { return new_connector; }
static struct ams667uu01 *bridge_to_ams667uu01(struct drm_bridge *b) { return b->ctx; }
static bool ams667uu01_bridge_self_refresh(struct drm_bridge *b, struct drm_atomic_commit *s, bool e) { return false; }
static int drm_atomic_commit(struct drm_atomic_commit *s) {
    assert(kms_locked && current->recovering && !current->lock.held); commits++;
    if (modeset_error) return modeset_error;
    drm_panel_disable(&current->panel); drm_panel_unprepare(&current->panel);
    drm_panel_prepare(&current->panel); drm_panel_enable(&current->panel);
    return 0;
}
"""
        funcs += '\n'.join(function(PANEL,n) for n in (
            'ams667uu01_recovery_cancelled','ams667uu01_esd_commit','ams667uu01_esd_recover',
            'ams667uu01_bridge_disable','ams667uu01_bridge_hpd_enable','ams667uu01_bridge_pre_enable'))
        main = r"""
int main(void) {
    struct regulator rails[2]={0}; struct gpio_desc reset={1};
    struct regulator_bulk_data supplies[2]={{&rails[0],"io"},{&rails[1],"ci"}};
    struct drm_device d={0}; struct drm_crtc_state cs={.active=true}; struct drm_crtc crtc={&cs};
    struct drm_connector_state ns={&crtc,0}; struct drm_connector conn={&ns,&d,0};
    struct mipi_dsi_device dsi={0};
    struct ams667uu01 c={.panel={.funcs=&panel_funcs}, .supplies=supplies,
        .reset_gpio=&reset,.dsi=&dsi,.monitoring=true};
    struct drm_bridge bridge={.ctx=&c}; current=&c; dsi.ctx=&c; new_connector=&conn;
    // No ESD GPIO: ordinary DSI prepare failure still has a recovery path.
    init_error=-EIO; ams667uu01_bridge_pre_enable(&bridge,NULL); drm_panel_enable(&c.panel);
    assert(c.connector==&conn);
    assert(prepare_result==-EIO && !c.panel.prepared && !c.powered && !c.enabled);
    assert(c.display_requested && c.recovery_requested && recover_queued==1 && !c.esd_recoveries);
    init_error=0; ams667uu01_esd_recover(&c.esd_recover_work.work);
    assert(c.panel.prepared && c.panel.enabled && c.powered && c.enabled && !c.last_error);
    assert(!c.recovery_requested && on_calls==2 && commits==1);
    drm_panel_disable(&c.panel); drm_panel_unprepare(&c.panel);
    // Persistent errors stop after three attempts without successful prepare.
    init_error=-EIO; drm_panel_prepare(&c.panel); drm_panel_enable(&c.panel);
    commits=recover_queued=0;
    for(unsigned i=1;i<=3;i++) {
        ams667uu01_esd_recover(&c.esd_recover_work.work);
        assert(c.esd_recoveries==i && commits==i && !c.powered && !c.enabled);
        assert(c.recovery_requested==(i<3));
    }
    int before=on_calls; ams667uu01_esd_recover(&c.esd_recover_work.work);
    assert(on_calls==before && c.last_error==-EIO && ns.link_status==DRM_MODE_LINK_STATUS_BAD);
    // Panel core skips callbacks after prepare failed; bridge disable must cancel.
    drm_panel_prepare(&c.panel); assert(c.recovery_requested && !c.panel.enabled);
    ams667uu01_bridge_disable(&bridge,NULL);
    assert(!c.recovery_requested && !c.display_requested);
    init_error=0; before=on_calls; ams667uu01_esd_recover(&c.esd_recover_work.work);
    assert(on_calls==before && !c.powered);
    // A queued request also obeys the actual CRTC DPMS state.
    init_error=-EIO; drm_panel_prepare(&c.panel); cs.active=false; before=on_calls;
    init_error=0; ams667uu01_esd_recover(&c.esd_recover_work.work); assert(on_calls==before);
    cs.active=true; ams667uu01_bridge_disable(&bridge,NULL);
    // Prepare can fail while monitoring is suspended; enable picks it up once.
    c.monitoring=false; init_error=-EIO; recover_queued=0; drm_panel_prepare(&c.panel);
    assert(c.recovery_requested && !recover_queued);
    ams667uu01_bridge_hpd_enable(&bridge); assert(recover_queued==1);
    init_error=0; ams667uu01_esd_recover(&c.esd_recover_work.work);
    assert(c.powered && c.enabled && !c.last_error);
    puts("P2-4: real panel-core failed prepare, transient recovery, 3-attempt stop, blank/DPMS cancellation and monitor resume PASS");
}
"""
        run_c(core.COMMON + core.PANEL + funcs + main)


    def test_damage_duplicate(self):
        dpu = function('drivers/gpu/drm/msm/disp/dpu1/dpu_plane.c', 'dpu_plane_duplicate_state')
        self.assertIn('__drm_atomic_helper_plane_duplicate_state', dpu)
        recovery = function(PANEL, 'ams667uu01_esd_commit')
        self.assertIn('drm_atomic_add_affected_planes', recovery)
        self.assertIn('mode_changed = true', recovery)
        self.assertNotIn('fb_damage_clips', recovery)
        shim = r"""
#include <assert.h>
#include <stdbool.h>
#include <string.h>
#include <stdio.h>
struct drm_framebuffer { int refs; };
struct drm_plane_state {
    struct drm_framebuffer *fb; void *fence, *commit, *fb_damage_clips; bool color_mgmt_changed;
};
struct drm_plane { struct drm_plane_state *state; };
static void drm_framebuffer_get(struct drm_framebuffer *f) { f->refs++; }
"""
        duplicate = function('drivers/gpu/drm/drm_atomic_state_helper.c',
                             '__drm_atomic_helper_plane_duplicate_state', linkage='void ')
        main = r"""
int main(void) {
    struct drm_framebuffer fb={1}; struct drm_plane_state old={&fb,&old,&old,&old,true}, next;
    struct drm_plane p={&old}; __drm_atomic_helper_plane_duplicate_state(&p,&next);
    assert(next.fb==&fb && fb.refs==2 && !next.fb_damage_clips && !next.fence && !next.commit);
    assert(old.fb_damage_clips==&old && !next.color_mgmt_changed);
    puts("P3-1: DPU uses generic duplicate; real duplicate clears damage, recovery retains affected planes and full modeset PASS");
}
"""
        run_c(shim + duplicate + main)


if __name__ == "__main__":
    unittest.main(verbosity=2)
