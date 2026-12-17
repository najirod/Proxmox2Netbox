"""Tests for VM identity, host, removal and LXC runtime IP sync behavior."""
import types

from tests.test_ip_sync import _sync_mod


class _FakeContentTypeManager:
    def get_for_model(self, model, for_concrete_model=False):
        return 'ct'


class _FakeTaggedQuerySet:
    def __init__(self, store, criteria):
        self._store = store
        self._criteria = criteria

    def _matches(self):
        return [item for item in self._store if all(item.get(k) == v for k, v in self._criteria.items())]

    def exists(self):
        return bool(self._matches())

    def delete(self):
        matches = self._matches()
        for item in matches:
            self._store.remove(item)
        return len(matches), {}


class _FakeTaggedItemManager:
    def __init__(self, store):
        self.store = store

    def filter(self, **criteria):
        return _FakeTaggedQuerySet(self.store, criteria)

    def create(self, **values):
        self.store.append(values)
        return values


def _tag(slug):
    return types.SimpleNamespace(slug=slug, pk=slug)


def _configure_tags(monkeypatch, store):
    monkeypatch.setattr(_sync_mod, "ContentType", types.SimpleNamespace(objects=_FakeContentTypeManager()))
    monkeypatch.setattr(_sync_mod, "TaggedItem", types.SimpleNamespace(objects=_FakeTaggedItemManager(store)))


# ---------------------------------------------------------------------------
# Task 1: base objects, plugin setting, tag helpers
# ---------------------------------------------------------------------------

def test_delete_removed_vms_defaults_false(monkeypatch):
    calls = []

    def _get_plugin_config(plugin, key, default=None):
        calls.append((plugin, key, default))
        return default

    monkeypatch.setattr(_sync_mod, "get_plugin_config", _get_plugin_config)
    assert _sync_mod._delete_removed_vms_enabled() is False
    assert calls == [("proxmox2netbox", "delete_removed_vms", False)]

    monkeypatch.setattr(_sync_mod, "get_plugin_config", lambda plugin, key, default=None: True)
    assert _sync_mod._delete_removed_vms_enabled() is True


def test_add_tag_keeps_managed_tag(monkeypatch):
    managed = _tag("proxmox2netbox")
    removed = _tag("proxmox-removed")
    store = [{"content_type": "ct", "object_id": 5, "tag": managed}]
    _configure_tags(monkeypatch, store)

    _sync_mod._add_tag(types.SimpleNamespace(pk=5), removed)
    _sync_mod._add_tag(types.SimpleNamespace(pk=5), removed)

    assert [item["tag"].slug for item in store] == ["proxmox2netbox", "proxmox-removed"]


def test_remove_tag_returns_whether_deleted(monkeypatch):
    removed = _tag("proxmox-removed")
    store = [{"content_type": "ct", "object_id": 5, "tag": removed}]
    _configure_tags(monkeypatch, store)
    vm = types.SimpleNamespace(pk=5)

    assert _sync_mod._has_tag(vm, removed) is True
    assert _sync_mod._remove_tag(vm, removed) is True
    assert _sync_mod._has_tag(vm, removed) is False
    assert _sync_mod._remove_tag(vm, removed) is False


def test_ensure_vmid_custom_field_sets_spec_values(monkeypatch):
    calls = []
    added = []
    custom_field = types.SimpleNamespace(object_types=types.SimpleNamespace(add=added.append))

    class _CustomFieldManager:
        def get_or_create(self, **kwargs):
            calls.append(kwargs)
            return custom_field, True

    class _ObjectTypeManager:
        def get_for_model(self, model):
            return ("object-type", model)

    vm_model = type("FakeVirtualMachine", (), {})
    monkeypatch.setattr(_sync_mod, "CustomField", types.SimpleNamespace(objects=_CustomFieldManager()))
    monkeypatch.setattr(_sync_mod, "ObjectType", types.SimpleNamespace(objects=_ObjectTypeManager()))
    monkeypatch.setattr(_sync_mod, "VirtualMachine", vm_model)

    assert _sync_mod._ensure_vmid_custom_field() is custom_field
    assert calls == [{
        "name": "proxmox_vmid",
        "defaults": {"type": "integer", "label": "Proxmox VMID", "ui_editable": "no"},
    }]
    assert added == [("object-type", vm_model)]


# ---------------------------------------------------------------------------
# Fake ORM / Proxmox client used by the VM sync tests
# ---------------------------------------------------------------------------

def _lookup(obj, key):
    if key == "tags__slug":
        return tuple(getattr(obj, "tag_slugs", ()))
    if key.startswith("custom_field_data__"):
        return (getattr(obj, "custom_field_data", None) or {}).get(key[len("custom_field_data__"):])
    return getattr(obj, key, None)


def _matches(obj, criteria):
    for key, value in criteria.items():
        if key.endswith("__iexact"):
            if str(_lookup(obj, key[:-8]) or "").lower() != str(value).lower():
                return False
        elif key.endswith("__in"):
            if _lookup(obj, key[:-4]) not in value:
                return False
        elif key == "tags__slug":
            if value not in _lookup(obj, key):
                return False
        elif _lookup(obj, key) != value:
            return False
    return True


class _FakeQuerySet:
    def __init__(self, items, log=None):
        self.items = list(items)
        self.log = log if log is not None else []

    def filter(self, **criteria):
        self.log.append(("filter", criteria))
        return _FakeQuerySet([o for o in self.items if _matches(o, criteria)], self.log)

    def exclude(self, **criteria):
        self.log.append(("exclude", criteria))
        return _FakeQuerySet([o for o in self.items if not _matches(o, criteria)], self.log)

    def order_by(self, *fields):
        return _FakeQuerySet(sorted(self.items, key=lambda o: o.pk), self.log)

    def select_related(self, *fields):
        return self

    def first(self):
        return self.items[0] if self.items else None

    def exists(self):
        return bool(self.items)

    def __iter__(self):
        return iter(self.items)


class _FakeVM:
    def __init__(self, pk, name, vmid=None, cluster="c1", status="active", role=None,
                 device=None, tag_slugs=("proxmox2netbox",)):
        self.pk = pk
        self.name = name
        self.cluster = cluster
        self.custom_field_data = {} if vmid is None else {"proxmox_vmid": vmid}
        self.status = status
        self.role = role
        self.role_id = getattr(role, "pk", None)
        self.site_id = None
        self.vcpus = None
        self.memory = None
        self.device = device
        self.device_id = getattr(device, "pk", None)
        self.tag_slugs = list(tag_slugs)
        self.saves = []
        self.deleted = False

    def save(self, update_fields=None):
        self.saves.append(list(update_fields or []))
        self.role_id = getattr(self.role, "pk", None)
        self.device_id = getattr(self.device, "pk", None)

    def delete(self):
        self.deleted = True


class _FakeVMManager:
    def __init__(self, vms):
        self.vms = list(vms)
        self.created = []
        self.log = []

    def filter(self, **criteria):
        return _FakeQuerySet(self.vms, self.log).filter(**criteria)

    def create(self, **kwargs):
        vm = _FakeVM(pk=1000 + len(self.created), name=kwargs["name"], cluster=kwargs["cluster"],
                     status=kwargs.get("status"), role=kwargs.get("role"), device=kwargs.get("device"),
                     tag_slugs=())
        vm.custom_field_data = dict(kwargs.get("custom_field_data") or {})
        vm.create_kwargs = kwargs
        self.created.append(vm)
        self.vms.append(vm)
        return vm


def _set_vms(monkeypatch, vms):
    manager = _FakeVMManager(vms)
    monkeypatch.setattr(_sync_mod, "VirtualMachine", types.SimpleNamespace(objects=manager))
    return manager


class _FakeNode:
    def __init__(self, qemu, lxc, failing):
        self.qemu = types.SimpleNamespace(get=self._getter(qemu, "qemu" in failing))
        self.lxc = types.SimpleNamespace(get=self._getter(lxc, "lxc" in failing))

    @staticmethod
    def _getter(items, fail):
        def _get():
            if fail:
                raise RuntimeError("fetch failed")
            return items
        return _get


class _FakeNodes:
    def __init__(self, layout, failing):
        self._layout = layout
        self._failing = failing

    def get(self):
        return [{"node": name} for name in self._layout]

    def __call__(self, node):
        qemu, lxc = self._layout[node]
        return _FakeNode(qemu, lxc, self._failing.get(node, ()))


_QEMU_ROLE = types.SimpleNamespace(pk=1, slug="qemu")
_LXC_ROLE = types.SimpleNamespace(pk=2, slug="lxc")


def _run_sync_vms(monkeypatch, layout, failing=None, endpoint_flags=None, device_map=None,
                  mark_removed=None, removed_tag_present=()):
    """Run _sync_vms against a fake Proxmox client; heavy helpers are stubbed out.

    layout: {node_name: ([qemu vm dicts], [lxc vm dicts])}
    """
    flags = {"sync_vm_interfaces": False, "sync_vm_disks": False}
    flags.update(endpoint_flags or {})
    endpoint = types.SimpleNamespace(netbox_vrf=None, **flags)
    client = types.SimpleNamespace(nodes=_FakeNodes(layout, failing or {}))
    session = types.SimpleNamespace(client=client, endpoint=endpoint)
    removed_tag = _tag("proxmox-removed")
    base = {"tag": _tag("proxmox2netbox"), "removed_tag": removed_tag, "qemu_role": _QEMU_ROLE,
            "lxc_role": _LXC_ROLE, "site": None}
    calls = {"mark_removed": [], "remove_tag": []}

    monkeypatch.setattr(_sync_mod, "_prefetch_vm_data", lambda *a, **kw: {})
    monkeypatch.setattr(_sync_mod, "_safe_add_tag", lambda obj, tag: None)
    monkeypatch.setattr(_sync_mod, "_set_vm_primary_ips", lambda *a, **kw: None)
    monkeypatch.setattr(_sync_mod, "_node_device_map", lambda *a, **kw: dict(device_map or {}), raising=False)
    monkeypatch.setattr(_sync_mod, "_has_tag", lambda obj, tag: obj.pk in removed_tag_present)

    def _remove_tag(obj, tag):
        calls["remove_tag"].append((obj, tag))
        return True

    monkeypatch.setattr(_sync_mod, "_remove_tag", _remove_tag)

    def _mark(cluster, base_, seen_pks, roles, delete):
        calls["mark_removed"].append({"seen_pks": set(seen_pks), "roles": list(roles), "delete": delete})
        return mark_removed or {"removed_vms": 0, "deleted_vms": 0}

    monkeypatch.setattr(_sync_mod, "_mark_removed_vms", _mark, raising=False)
    monkeypatch.setattr(_sync_mod, "_delete_removed_vms_enabled", lambda: False)

    counters = _sync_mod._sync_vms(session, "c1", base)
    return counters, calls, base


def _vm_data(vmid, name, status="running"):
    return {"vmid": vmid, "name": name, "status": status}


# ---------------------------------------------------------------------------
# Task 2: match by VMID, rename, name collisions
# ---------------------------------------------------------------------------

def test_find_vm_prefers_vmid_over_name(monkeypatch):
    _set_vms(monkeypatch, [_FakeVM(1, "vm-a", vmid=101), _FakeVM(2, "vm-b")])
    assert _sync_mod._find_vm("c1", 101, "vm-b").pk == 1


def test_find_vm_name_fallback_ignores_vms_with_other_vmid(monkeypatch):
    _set_vms(monkeypatch, [_FakeVM(1, "vm-a", vmid=999)])
    assert _sync_mod._find_vm("c1", 101, "vm-a") is None


def test_find_vm_name_fallback_case_insensitive(monkeypatch):
    _set_vms(monkeypatch, [_FakeVM(1, "VM-A")])
    assert _sync_mod._find_vm("c1", 101, "vm-a").pk == 1


def test_find_vm_scoped_to_cluster(monkeypatch):
    _set_vms(monkeypatch, [_FakeVM(1, "vm-a", vmid=101, cluster="other")])
    assert _sync_mod._find_vm("c1", 101, "vm-a") is None


def test_apply_vm_identity_backfills_vmid_and_renames(monkeypatch):
    vm = _FakeVM(1, "old")
    _set_vms(monkeypatch, [vm])

    fields = _sync_mod._apply_vm_identity(vm, 101, "new", "c1")

    assert set(fields) == {"name", "custom_field_data"}
    assert vm.name == "new"
    assert _sync_mod._get_vmid(vm) == 101


def test_apply_vm_identity_no_changes_when_in_sync(monkeypatch):
    vm = _FakeVM(1, "vm-a", vmid=101)
    _set_vms(monkeypatch, [vm])
    assert _sync_mod._apply_vm_identity(vm, 101, "vm-a", "c1") == []


def test_apply_vm_identity_skips_rename_on_collision(monkeypatch):
    vm = _FakeVM(1, "old", vmid=101)
    _set_vms(monkeypatch, [vm, _FakeVM(2, "NEW")])

    fields = _sync_mod._apply_vm_identity(vm, 101, "new", "c1")

    assert vm.name == "old"
    assert "name" not in fields


def test_sync_vms_skips_create_on_name_collision(monkeypatch):
    manager = _set_vms(monkeypatch, [_FakeVM(1, "vm-a", vmid=999)])

    counters, _, _ = _run_sync_vms(monkeypatch, {"node1": ([_vm_data(101, "vm-a")], [])})

    assert counters["skipped_vms"] == 1
    assert counters["created_vms"] == 0
    assert manager.created == []


def test_sync_vms_creates_vm_with_vmid(monkeypatch):
    manager = _set_vms(monkeypatch, [])

    counters, _, _ = _run_sync_vms(monkeypatch, {"node1": ([_vm_data(101, "vm-a")], [])})

    assert counters["created_vms"] == 1
    assert manager.created[0].create_kwargs["custom_field_data"] == {"proxmox_vmid": 101}


def test_sync_vms_renames_matched_vm(monkeypatch):
    vm = _FakeVM(1, "old", vmid=101, role=_QEMU_ROLE)
    _set_vms(monkeypatch, [vm])

    counters, _, _ = _run_sync_vms(monkeypatch, {"node1": ([_vm_data(101, "new")], [])})

    assert vm.name == "new"
    assert "name" in vm.saves[-1]
    assert counters["created_vms"] == 0


# ---------------------------------------------------------------------------
# Task 3: VM host (vm.device)
# ---------------------------------------------------------------------------

def _device(pk, name, cluster="c1"):
    return types.SimpleNamespace(pk=pk, name=name, cluster=cluster)


def _set_node_mapping(monkeypatch, devices, mappings):
    mapping_objs = [types.SimpleNamespace(pk=i, node_name=n, custom_name=c, endpoint="ep")
                    for i, (n, c) in enumerate(mappings.items())]
    monkeypatch.setattr(_sync_mod, "Device", types.SimpleNamespace(objects=_FakeVMManager(devices)))
    monkeypatch.setattr(_sync_mod, "ProxmoxNodeTypeMapping", types.SimpleNamespace(objects=_FakeVMManager(mapping_objs)))


def test_node_device_map_uses_custom_name_then_node_name(monkeypatch):
    host1 = _device(11, "host-1")
    node2 = _device(12, "node2")
    _set_node_mapping(monkeypatch, [host1, node2, _device(13, "node1")], {"node1": "host-1"})

    result = _sync_mod._node_device_map("ep", "c1", ["node1", "node2"])

    assert result == {"node1": host1, "node2": node2}


def test_node_device_map_falls_back_when_custom_name_missing(monkeypatch):
    node1 = _device(13, "node1")
    _set_node_mapping(monkeypatch, [node1], {"node1": "host-1"})

    assert _sync_mod._node_device_map("ep", "c1", ["node1"]) == {"node1": node1}


def test_node_device_map_omits_unknown_nodes(monkeypatch):
    _set_node_mapping(monkeypatch, [_device(11, "node1", cluster="other")], {})

    assert "node1" not in _sync_mod._node_device_map("ep", "c1", ["node1"])


def test_sync_vms_updates_device_on_migration(monkeypatch):
    old_host = _device(11, "node1")
    new_host = _device(12, "node2")
    vm = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE, device=old_host)
    _set_vms(monkeypatch, [vm])

    _run_sync_vms(monkeypatch, {"node2": ([_vm_data(101, "vm-a")], [])},
                  device_map={"node1": old_host, "node2": new_host})

    assert vm.device is new_host
    assert "device" in vm.saves[-1]


def test_sync_vms_keeps_device_when_node_unknown(monkeypatch):
    old_host = _device(11, "node1")
    vm = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE, device=old_host)
    _set_vms(monkeypatch, [vm])

    _run_sync_vms(monkeypatch, {"node2": ([_vm_data(101, "vm-a")], [])}, device_map={})

    assert vm.device is old_host
    assert all("device" not in fields for fields in vm.saves)


def test_sync_vms_sets_device_on_create(monkeypatch):
    host = _device(12, "node2")
    manager = _set_vms(monkeypatch, [])

    _run_sync_vms(monkeypatch, {"node2": ([_vm_data(101, "vm-a")], [])}, device_map={"node2": host})

    assert manager.created[0].create_kwargs["device"] is host


# ---------------------------------------------------------------------------
# Task 4: LXC runtime IPs
# ---------------------------------------------------------------------------

def _lxc_client(payload=None, error=None):
    def _get():
        if error is not None:
            raise error
        return payload

    def _lxc(vmid):
        return types.SimpleNamespace(interfaces=types.SimpleNamespace(get=_get))

    return types.SimpleNamespace(nodes=lambda node: types.SimpleNamespace(lxc=_lxc))


def test_lxc_ips_parses_inet_and_inet6():
    client = _lxc_client([
        {"name": "lo", "hwaddr": "00:00:00:00:00:00", "inet": "127.0.0.1/8"},
        {"name": "eth0", "hwaddr": "aa:bb:cc:00:00:01", "inet": "10.0.0.5/24",
         "inet6": ["fe80::1/64", "2001:db8::5/64"]},
    ])

    assert _sync_mod._try_lxc_ips_by_mac(client, "node1", 201) == {
        "AA:BB:CC:00:00:01": ["10.0.0.5/24", "2001:db8::5/64"],
    }


def test_lxc_ips_skips_invalid_and_missing_mac():
    client = _lxc_client([
        {"name": "eth0", "hwaddr": "", "inet": "10.0.0.5/24"},
        {"name": "eth1", "hwaddr": "aa:bb:cc:00:00:02", "inet": "not-an-ip"},
    ])

    assert _sync_mod._try_lxc_ips_by_mac(client, "node1", 201) == {}


def test_lxc_ips_returns_empty_on_api_error():
    client = _lxc_client(error=RuntimeError("container not running"))

    assert _sync_mod._try_lxc_ips_by_mac(client, "node1", 201) == {}


class _FakeIfaceManager:
    def __init__(self):
        self.created = []

    def filter(self, **kwargs):
        return []

    def create(self, **kwargs):
        iface = types.SimpleNamespace(pk=500 + len(self.created), **kwargs)
        self.created.append(iface)
        return iface


def _run_upsert_interfaces(monkeypatch, config, vm_type, prefetched=None, lazy=None):
    synced = []
    monkeypatch.setattr(_sync_mod, "VMInterface", types.SimpleNamespace(objects=_FakeIfaceManager()))
    monkeypatch.setattr(_sync_mod, "_sync_iface_mac", lambda iface, mac: None)
    monkeypatch.setattr(_sync_mod, "_safe_add_tag", lambda obj, tag: None)
    monkeypatch.setattr(_sync_mod, "_sync_iface_ips",
                        lambda vm, iface, ips, **kw: synced.append(list(ips)))
    monkeypatch.setattr(_sync_mod, "_try_lxc_ips_by_mac", lambda c, n, v: dict(lazy or {}))
    nets = _sync_mod._extract_vm_config_networks(config)
    candidates = _sync_mod._upsert_vm_interfaces(
        object(), nets, _tag("proxmox2netbox"),
        client=object(), node="node1", vmid=201, vm_type=vm_type, config=config,
        prefetched_agent_ips=prefetched,
    )
    return synced, candidates


def test_upsert_interfaces_uses_lxc_runtime_ips_when_config_dhcp(monkeypatch):
    config = {"net0": "name=eth0,hwaddr=AA:BB:CC:00:00:01,bridge=vmbr0,ip=dhcp"}

    synced, candidates = _run_upsert_interfaces(
        monkeypatch, config, "lxc", prefetched={"AA:BB:CC:00:00:01": ["10.0.0.5/24"]})

    assert synced == [["10.0.0.5/24"]]
    assert candidates == ["10.0.0.5/24"]


def test_upsert_interfaces_lazy_fetches_lxc_runtime_ips(monkeypatch):
    config = {"net0": "name=eth0,hwaddr=AA:BB:CC:00:00:01,bridge=vmbr0,ip=dhcp"}

    synced, _ = _run_upsert_interfaces(
        monkeypatch, config, "lxc", prefetched=None, lazy={"AA:BB:CC:00:00:01": ["10.0.0.7/24"]})

    assert synced == [["10.0.0.7/24"]]


def test_upsert_interfaces_prefers_lxc_config_ip(monkeypatch):
    config = {"net0": "name=eth0,hwaddr=AA:BB:CC:00:00:01,bridge=vmbr0,ip=10.0.0.9/24"}

    synced, candidates = _run_upsert_interfaces(
        monkeypatch, config, "lxc", prefetched={"AA:BB:CC:00:00:01": ["10.0.0.5/24"]})

    assert synced == [["10.0.0.9/24"]]
    assert candidates == ["10.0.0.9/24"]


def test_prefetch_fetches_lxc_runtime_ips(monkeypatch):
    monkeypatch.setattr(_sync_mod, "_fetch_vm_config", lambda client, node, vm_type, vmid: {"k": vmid})
    monkeypatch.setattr(_sync_mod, "_try_lxc_ips_by_mac", lambda c, n, v: {"AA:BB:CC:00:00:01": ["10.0.0.5/24"]})

    result = _sync_mod._prefetch_vm_data(object(), "node1", [{"vmid": 201}], "lxc")

    assert result[201]["agent_ips"] == {"AA:BB:CC:00:00:01": ["10.0.0.5/24"]}


def test_prefetch_skips_lxc_runtime_ips_when_disabled(monkeypatch):
    monkeypatch.setattr(_sync_mod, "_fetch_vm_config", lambda client, node, vm_type, vmid: {})
    monkeypatch.setattr(_sync_mod, "_try_lxc_ips_by_mac", lambda c, n, v: {"X": ["10.0.0.5/24"]})

    result = _sync_mod._prefetch_vm_data(object(), "node1", [{"vmid": 201}], "lxc", use_guest_agent_ips=False)

    assert result[201]["agent_ips"] == {}


def test_lxc_ips_parses_ip_addresses_list_and_dedupes():
    client = _lxc_client([
        {"name": "eth0", "hwaddr": "aa:bb:cc:00:00:01", "inet": "10.0.0.5/24",
         "ip-addresses": [
             {"ip-address": "10.0.0.5", "prefix": 24, "ip-address-type": "inet"},
             {"ip-address": "10.0.0.6", "prefix": 24, "ip-address-type": "inet"},
         ]},
    ])

    assert _sync_mod._try_lxc_ips_by_mac(client, "node1", 201) == {
        "AA:BB:CC:00:00:01": ["10.0.0.5/24", "10.0.0.6/24"],
    }


# ---------------------------------------------------------------------------
# Task 5: removed VMs (mark / delete / restore) with fetch guard
# ---------------------------------------------------------------------------

def _run_mark_removed(monkeypatch, vms, seen_pks=(), roles=(_QEMU_ROLE, _LXC_ROLE), delete=False,
                      removed_present=()):
    manager = _set_vms(monkeypatch, vms)
    added = []
    present = set(removed_present)
    monkeypatch.setattr(_sync_mod, "_has_tag", lambda obj, tag: obj.pk in present)
    monkeypatch.setattr(_sync_mod, "_add_tag", lambda obj, tag: added.append((obj.pk, tag.slug)))
    base = {"tag": _tag("proxmox2netbox"), "removed_tag": _tag("proxmox-removed")}
    result = _sync_mod._mark_removed_vms("c1", base, set(seen_pks), list(roles), delete)
    return result, added, manager


def test_mark_removed_sets_decommissioning_and_tag(monkeypatch):
    vm = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE)

    result, added, _ = _run_mark_removed(monkeypatch, [vm])

    assert vm.status == "decommissioning"
    assert vm.saves == [["status"]]
    assert added == [(1, "proxmox-removed")]
    assert "proxmox2netbox" in vm.tag_slugs
    assert vm.deleted is False
    assert result == {"removed_vms": 1, "deleted_vms": 0}


def test_mark_removed_is_idempotent(monkeypatch):
    vm = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE, status="decommissioning")

    result, added, _ = _run_mark_removed(monkeypatch, [vm], removed_present={1})

    assert vm.saves == []
    assert added == []
    assert result == {"removed_vms": 0, "deleted_vms": 0}


def test_mark_removed_deletes_when_enabled(monkeypatch):
    vm = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE)

    result, added, _ = _run_mark_removed(monkeypatch, [vm], delete=True)

    assert vm.deleted is True
    assert added == []
    assert result == {"removed_vms": 0, "deleted_vms": 1}


def test_mark_removed_excludes_seen_untagged_and_other_roles(monkeypatch):
    seen = _FakeVM(1, "vm-seen", role=_QEMU_ROLE)
    manual = _FakeVM(2, "vm-manual", role=_QEMU_ROLE, tag_slugs=())
    lxc = _FakeVM(3, "ct-a", role=_LXC_ROLE)
    other_cluster = _FakeVM(4, "vm-x", role=_QEMU_ROLE, cluster="other")
    gone = _FakeVM(5, "vm-gone", role=_QEMU_ROLE)

    result, _, manager = _run_mark_removed(
        monkeypatch, [seen, manual, lxc, other_cluster, gone], seen_pks={1}, roles=[_QEMU_ROLE])

    assert [vm.pk for vm in (seen, manual, lxc, other_cluster, gone) if vm.status == "decommissioning"] == [5]
    assert ("filter", {"cluster": "c1", "tags__slug": "proxmox2netbox", "role__in": [_QEMU_ROLE]}) in manager.log
    assert result["removed_vms"] == 1


def test_mark_removed_noop_without_roles(monkeypatch):
    vm = _FakeVM(1, "vm-a", role=_QEMU_ROLE)

    result, _, _ = _run_mark_removed(monkeypatch, [vm], roles=[])

    assert vm.status == "active"
    assert result == {"removed_vms": 0, "deleted_vms": 0}


def test_sync_vms_prunes_with_seen_pks_and_enabled_roles(monkeypatch):
    vm = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE)
    _set_vms(monkeypatch, [vm])

    counters, calls, _ = _run_sync_vms(
        monkeypatch, {"node1": ([_vm_data(101, "vm-a")], [])},
        mark_removed={"removed_vms": 2, "deleted_vms": 0})

    assert calls["mark_removed"] == [{"seen_pks": {1}, "roles": [_QEMU_ROLE, _LXC_ROLE], "delete": False}]
    assert counters["removed_vms"] == 2
    assert counters["deleted_vms"] == 0


def test_mark_removed_ignores_disabled_vm_type_roles(monkeypatch):
    _set_vms(monkeypatch, [])

    _, calls, _ = _run_sync_vms(monkeypatch, {"node1": ([], [])},
                                endpoint_flags={"sync_lxc_containers": False})

    assert calls["mark_removed"][0]["roles"] == [_QEMU_ROLE]


def test_sync_vms_skips_pruning_when_vm_list_fetch_fails(monkeypatch):
    _set_vms(monkeypatch, [])

    counters, calls, _ = _run_sync_vms(
        monkeypatch, {"node1": ([_vm_data(101, "vm-a")], []), "node2": ([], [])},
        failing={"node2": ("qemu",)})

    assert calls["mark_removed"] == []
    assert counters["removed_vms"] == 0
    assert counters["created_vms"] == 1


def test_sync_vms_skips_pruning_when_no_nodes(monkeypatch):
    _set_vms(monkeypatch, [_FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE)])

    _, calls, _ = _run_sync_vms(monkeypatch, {})

    assert calls["mark_removed"] == []


def test_sync_vms_restores_reappeared_vm(monkeypatch):
    vm = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE, status="decommissioning")
    _set_vms(monkeypatch, [vm])

    _, calls, base = _run_sync_vms(monkeypatch, {"node1": ([_vm_data(101, "vm-a")], [])},
                                   removed_tag_present={1})

    assert calls["remove_tag"] == [(vm, base["removed_tag"])]
    assert vm.status == "active"


def test_sync_vms_does_not_touch_removed_tag_when_absent(monkeypatch):
    vm = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE)
    _set_vms(monkeypatch, [vm])

    _, calls, _ = _run_sync_vms(monkeypatch, {"node1": ([_vm_data(101, "vm-a")], [])})

    assert calls["remove_tag"] == []


# ---------------------------------------------------------------------------
# Final review fixes: VMID reuse and re-created VMs blocked by removed records
# ---------------------------------------------------------------------------

def test_sync_vms_releases_reused_vmid_from_removed_record(monkeypatch):
    old = _FakeVM(1, "vm-old", vmid=101, role=_QEMU_ROLE, status="decommissioning")
    manager = _set_vms(monkeypatch, [old])

    counters, calls, _ = _run_sync_vms(monkeypatch, {"node1": ([_vm_data(101, "vm-new")], [])},
                                       removed_tag_present={1})

    assert old.name == "vm-old"
    assert old.status == "decommissioning"
    assert _sync_mod._get_vmid(old) is None
    assert ["custom_field_data"] in old.saves
    assert calls["remove_tag"] == []
    assert counters["created_vms"] == 1
    assert manager.created[0].create_kwargs["custom_field_data"] == {"proxmox_vmid": 101}


def test_sync_vms_adopts_removed_record_with_same_name(monkeypatch):
    old = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE, status="decommissioning")
    manager = _set_vms(monkeypatch, [old])

    counters, calls, base = _run_sync_vms(monkeypatch, {"node1": ([_vm_data(105, "vm-a")], [])},
                                          removed_tag_present={1})

    assert manager.created == []
    assert counters["skipped_vms"] == 0
    assert _sync_mod._get_vmid(old) == 105
    assert calls["remove_tag"] == [(old, base["removed_tag"])]
    assert old.status == "active"


def test_sync_vms_keeps_removed_record_when_vmid_and_name_match(monkeypatch):
    old = _FakeVM(1, "vm-a", vmid=101, role=_QEMU_ROLE, status="decommissioning")
    manager = _set_vms(monkeypatch, [old])

    _, calls, _ = _run_sync_vms(monkeypatch, {"node1": ([_vm_data(101, "VM-A")], [])},
                                removed_tag_present={1})

    assert manager.created == []
    assert _sync_mod._get_vmid(old) == 101
    assert len(calls["remove_tag"]) == 1
