#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Run CCF rate-change paths with host-side clock provider fault injection."""
import importlib
import unittest

support = importlib.import_module("test-rest-fixes")
CLOCK = "drivers/clk/clk.c"

RATE_FIXTURE = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <errno.h>
typedef unsigned char u8;
#define ERR_PTR(e) ((void *)(long)(e))
#define PTR_ERR(p) ((int)(long)(p))
#define IS_ERR(p) ((unsigned long)(p) >= (unsigned long)-4095)
#define CLK_SET_RATE_UNGATE 1
#define CLK_OPS_PARENT_ENABLE 2
#define CLK_RECALC_NEW_RATES 4
#define NOTIFY_DONE 0
#define NOTIFY_STOP_MASK 0x8000
#define PRE_RATE_CHANGE 1
#define POST_RATE_CHANGE 2
#define ABORT_RATE_CHANGE 4
#define pr_debug(...)
#define trace_clk_set_parent(...)
#define trace_clk_set_parent_complete(...)
#define trace_clk_set_rate(...)
#define trace_clk_set_rate_complete(...)
#define offsetof_member(type, member) offsetof(type, member)
#define container_of(p, type, member) ((type *)((char *)(p) - offsetof_member(type, member)))
struct hlist_node { struct hlist_node *next; };
struct hlist_head { struct hlist_node *first; };
#define node_core(n) ((n) ? container_of(n, struct clk_core, child_node) : NULL)
#define hlist_for_each_entry(child, head, member) \
    for (child = node_core((head)->first); child; child = node_core(child->member.next))
#define hlist_for_each_entry_safe(child, tmp, head, member) \
    for (child = node_core((head)->first); child && ((tmp = child->member.next), 1); \
         child = node_core(tmp))
struct list_head { struct list_head *next, *prev; };
#define LIST_HEAD(name) struct list_head name = {&name, &name}
#define INIT_LIST_HEAD(h) do { (h)->next = (h); (h)->prev = (h); } while (0)
static bool list_empty(struct list_head *h) { return h->next == h; }
static void list_add_tail(struct list_head *n, struct list_head *h)
{
    n->prev=h->prev;
    n->next=h;
    h->prev->next=n;
    h->prev=n;
}
static void list_del_init(struct list_head *n)
{
    n->prev->next=n->next;
    n->next->prev=n->prev;
    INIT_LIST_HEAD(n);
}
#define list_first_entry(h, type, member) container_of((h)->next, type, member)
struct clk_core;
struct clk_ops {
    int (*set_rate_and_parent)(struct clk_core *, unsigned long, unsigned long, u8);
    int (*set_parent)(struct clk_core *, u8);
    int (*set_rate)(struct clk_core *, unsigned long, unsigned long);
};
struct clk_core {
    const char *name;
    struct clk_core *parent, *new_parent, *new_child, *hw;
    const struct clk_ops *ops;
    struct hlist_head children;
    struct hlist_node child_node;
    struct list_head rate_change_node;
    unsigned long rate, new_rate, req_rate, flags, programmed;
    unsigned notifier_count, prepare_count, enable_count, pm_count;
    u8 new_parent_index;
    int notify[8], notifications, prepare_error, enable_error, set_error, calls;
};
static struct clk_core *top_clock;
static unsigned long clk_core_req_round_rate_nolock(struct clk_core *c, unsigned long r)
{ return r; }
static unsigned long clk_core_get_rate_nolock(struct clk_core *c) { return c->rate; }
static bool clk_core_rate_is_protected(struct clk_core *c) { return false; }
static struct clk_core *clk_calc_new_rates(struct clk_core *c, unsigned long r)
{ return top_clock; }
static int clk_pm_runtime_get(struct clk_core *c) { c->pm_count++; return 0; }
static void clk_pm_runtime_put(struct clk_core *c) { assert(c->pm_count); c->pm_count--; }
static int clk_core_prepare(struct clk_core *c)
{
    if (c->prepare_error)
        return c->prepare_error;
    c->prepare_count++;
    return 0;
}
static int clk_core_enable_lock(struct clk_core *c)
{
    if (c->enable_error)
        return c->enable_error;
    c->enable_count++;
    return 0;
}
static void clk_core_disable_lock(struct clk_core *c) { assert(c->enable_count); c->enable_count--; }
static void clk_core_unprepare(struct clk_core *c) { assert(c->prepare_count); c->prepare_count--; }
static int clk_core_prepare_enable(struct clk_core *c)
{
    if (!c)
        return 0;
    int ret = clk_core_prepare(c);
    if (ret)
        return ret;
    ret = clk_core_enable_lock(c);
    if (ret)
        clk_core_unprepare(c);
    return ret;
}
static void clk_core_disable_unprepare(struct clk_core *c)
{
    if (c) {
        clk_core_disable_lock(c);
        clk_core_unprepare(c);
    }
}
static unsigned long clk_enable_lock(void) { return 0; }
static void clk_enable_unlock(unsigned long flags) { }
static void clk_reparent(struct clk_core *c, struct clk_core *p)
{
    assert(!c->parent || c->parent->children.first == &c->child_node);
    if (c->parent)
        c->parent->children.first = c->child_node.next;
    if (p) {
        if (p->new_child == c)
            p->new_child = NULL;
        c->child_node.next = p->children.first;
        p->children.first = &c->child_node;
    }
    c->parent = p;
}
static struct clk_core *__clk_set_parent_before(struct clk_core *c, struct clk_core *p,
                                                bool enable_parents)
{
    if (p->prepare_error)
        return ERR_PTR(p->prepare_error);
    struct clk_core *old = c->parent;
    clk_reparent(c, p);
    return old;
}
static void __clk_set_parent_after(struct clk_core *c, struct clk_core *p,
                                   struct clk_core *old, bool enable_parents) { }
static unsigned long clk_recalc(struct clk_core *c, unsigned long parent_rate)
{ return c->programmed ? c->programmed : parent_rate; }
static void __clk_recalc_rates(struct clk_core *c, bool update_req, unsigned long msg)
{
    struct clk_core *child;
    c->rate = clk_recalc(c, c->parent ? c->parent->rate : 0);
    hlist_for_each_entry(child, &c->children, child_node)
        __clk_recalc_rates(child, update_req, msg);
}
static int __clk_notify(struct clk_core *c, unsigned long event,
                        unsigned long old_rate, unsigned long new_rate)
{
    c->notify[c->notifications++] = event;
    return NOTIFY_DONE;
}
static int set_rate(struct clk_core *c, unsigned long rate, unsigned long parent)
{
    c->calls++;
    if (c->set_error)
        return c->set_error;
    c->programmed = rate;
    return 0;
}
static int set_rate_and_parent(struct clk_core *c, unsigned long rate,
                               unsigned long parent, u8 index)
{
    return set_rate(c, rate, parent);
}
static const struct clk_ops ops = {.set_rate = set_rate, .set_rate_and_parent = set_rate_and_parent};
static const struct clk_ops pass_through;
static void init_core(struct clk_core *c, const struct clk_ops *ops,
                      unsigned long old, unsigned long new)
{
    *c = (struct clk_core){.ops=ops, .hw=c, .rate=old, .req_rate=old, .new_rate=new,
                           .notifier_count=1};
    INIT_LIST_HEAD(&c->rate_change_node);
}
'''


def rate_functions():
    return "\n".join(support.function(CLOCK, name) for name in (
        "clk_propagate_rate_change", "clk_change_rate", "clk_core_set_rate_nolock"
    ))


class ClockFixes(unittest.TestCase):
    def test_orphan_adoption(self):
        orphan_pass = support.function(CLOCK, "clk_core_reparent_orphans_nolock")
        before = support.function(CLOCK, "__clk_set_parent_before")
        after = support.function(CLOCK, "__clk_set_parent_after")
        fixture = RATE_FIXTURE[:RATE_FIXTURE.index("static struct clk_core *__clk_set_parent_before")]
        fixture = fixture.replace(
            "assert(!c->parent || c->parent->children.first == &c->child_node);",
            "if (!c->parent) clk_orphan_list.first = c->child_node.next;"
        ).replace("static void clk_reparent(", "static struct hlist_head clk_orphan_list;\nstatic void clk_reparent(")
        fixture = fixture.replace("assert(c->enable_count); c->enable_count--;",
                                  "assert(c->enable_count);\n"
                                  "    if (!--c->enable_count && c->parent)\n"
                                  "        clk_core_disable_lock(c->parent);")
        retry = support.function(CLOCK, "clk_core_retry_orphans")
        support.run_c(fixture + r'''
#define HZ 100
struct work_struct { int unused; };
static struct work_struct clk_orphan_retry;
static bool queued, prepare_locked;
static void clk_prepare_lock(void) { assert(!prepare_locked); prepare_locked=true; }
static void clk_prepare_unlock(void) { assert(prepare_locked); prepare_locked=false; }
static void schedule_delayed_work(struct work_struct *work, unsigned long delay)
{
    assert(work == &clk_orphan_retry && delay);
    queued = true;
}
static struct clk_core *available_parent;
static struct clk_core *__clk_init_parent(struct clk_core *core) { return available_parent; }
static void __clk_recalc_accuracies(struct clk_core *core) { }
static void __clk_recalc_rates(struct clk_core *core, bool update_req, unsigned long msg)
{
    core->rate = core->parent->rate;
    if (update_req)
        core->req_rate = core->rate;
}
''' + before + after + orphan_pass + retry + r'''
static void run_case(bool prepared, bool enabled)
{
    struct clk_core orphan = {.prepare_count=prepared, .enable_count=enabled,
                              .flags=CLK_OPS_PARENT_ENABLE};
    struct clk_core parent = {.rate=100, .prepare_error=-EAGAIN};
    clk_orphan_list.first = &orphan.child_node;
    queued = false;
    available_parent = &parent;
    clk_core_reparent_orphans_nolock();
    if (prepared) {
        assert(queued && !orphan.parent && !parent.prepare_count && !parent.enable_count);
        parent.prepare_error = 0;
        queued = false;
        clk_core_retry_orphans(&clk_orphan_retry);
    }
    assert(!queued && orphan.parent == &parent && !clk_orphan_list.first);
    assert(orphan.rate == 100 && orphan.req_rate == 100);
    assert(orphan.prepare_count == prepared && orphan.enable_count == enabled);
    assert(parent.prepare_count == prepared && parent.enable_count == enabled);
    assert(!prepare_locked);
}
int main(void)
{
    run_case(false, false);
    run_case(true, false);
    run_case(true, true);
}
''')

    def test_rate_temporary_references(self):
        support.run_c(RATE_FIXTURE + rate_functions() + r'''
static void run_case(unsigned long flag, bool fail_enable, bool prepared)
{
    struct clk_core parent, child, *temporary;
    init_core(&parent, &pass_through, 100, 100);
    init_core(&child, &ops, 100, 200);
    parent.programmed=100;
    child.parent=&parent;
    parent.children.first=&child.child_node;
    child.flags=flag;
    top_clock=&child;
    temporary=flag==CLK_SET_RATE_UNGATE ? &child : &parent;
    temporary->prepare_count=prepared;
    if (fail_enable)
        temporary->enable_error=-EIO;
    else
        temporary->prepare_error=-EAGAIN;
    assert(clk_core_set_rate_nolock(&child,200)==(fail_enable ? -EIO : -EAGAIN));
    assert(!child.calls && child.rate==100 && child.req_rate==100);
    assert(temporary->prepare_count==prepared && !temporary->enable_count);
    assert(child.notifications==2 && child.notify[1]==ABORT_RATE_CHANGE);
    temporary->prepare_error=temporary->enable_error=0;
    assert(!clk_core_set_rate_nolock(&child,200));
    assert(child.calls==1 && child.rate==200 && child.req_rate==200);
    assert(temporary->prepare_count==prepared && !temporary->enable_count);
    assert(child.notifications==4 && child.notify[3]==POST_RATE_CHANGE);
}
int main(void)
{
    for (int fail_enable=0; fail_enable<2; fail_enable++)
        for (int prepared=0; prepared<2; prepared++) {
            run_case(CLK_SET_RATE_UNGATE, fail_enable, prepared);
            run_case(CLK_OPS_PARENT_ENABLE, fail_enable, prepared);
        }
}
''')

    def test_rate_failure_with_partial_commit(self):
        support.run_c(RATE_FIXTURE + rate_functions() + r'''
static void run_case(bool fail_prepare)
{
    struct clk_core parent, old, child, sibling;
    init_core(&parent, &ops, 100, 200);
    init_core(&old, &pass_through, 100, 100);
    init_core(&sibling, &pass_through, 100, 200);
    init_core(&child, &ops, 100, 200);
    old.programmed=100;
    child.parent=&old;
    old.children.first=&child.child_node;
    parent.children.first=&sibling.child_node;
    sibling.parent=&parent;
    parent.new_child=&child;
    child.new_parent=&parent;
    top_clock=&parent;
    if (fail_prepare)
        parent.prepare_error=-EAGAIN;
    else
        child.set_error=-EIO;
    assert(clk_core_set_rate_nolock(&child,200)==(fail_prepare ? -EAGAIN : -EIO));
    assert(parent.rate==200 && sibling.rate==200 && parent.calls==1);
    assert(child.rate==100 && child.req_rate==100 && child.parent==&old);
    assert(!parent.pm_count && !child.pm_count && !sibling.pm_count);
    assert(parent.notifications==2 && parent.notify[0]==PRE_RATE_CHANGE &&
           parent.notify[1]==POST_RATE_CHANGE);
    assert(sibling.notifications==2 && sibling.notify[0]==PRE_RATE_CHANGE &&
           sibling.notify[1]==POST_RATE_CHANGE);
    assert(child.notifications==2 && child.notify[0]==PRE_RATE_CHANGE &&
           child.notify[1]==ABORT_RATE_CHANGE);
    assert(child.calls==!fail_prepare);
}
int main(void)
{
    run_case(true);
    run_case(false);
}
''')


if __name__ == "__main__":
    unittest.main(verbosity=2)
