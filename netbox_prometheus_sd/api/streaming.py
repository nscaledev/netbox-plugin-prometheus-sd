import json
from collections import defaultdict
from functools import lru_cache
from itertools import islice

from django.contrib.contenttypes.models import ContentType
from django.db.models import Subquery
from django.http import HttpResponse, StreamingHttpResponse
from django.utils.cache import patch_vary_headers

from dcim.models import Device, Location
from extras.models import ConfigContext, TaggedItem
from ipam.models import IPAddress, Service
from tenancy.models import ContactAssignment
from virtualization.models import Cluster, VirtualMachine

from .utils import LabelDict

try:
    from opentelemetry import trace

    _tracer = trace.get_tracer("netbox.prometheus_sd")
except (ImportError, AttributeError):

    class _DummySpan:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def set_attribute(self, *args):
            pass

    class _DummyTracer:
        def start_as_current_span(self, name, *args, **kwargs):
            return _DummySpan()

    _tracer = _DummyTracer()


DEFAULT_CHUNK_SIZE = 10000


@lru_cache(maxsize=1)
def _service_has_parent_gfk():
    return any(f.name == "parent_object_type" for f in Service._meta.get_fields())


@lru_cache(maxsize=1)
def _contact_ct_field():
    return (
        "object_type"
        if any(f.name == "object_type" for f in ContactAssignment._meta.get_fields())
        else "content_type"
    )


@lru_cache(maxsize=1)
def _cluster_has_scope():
    return hasattr(Cluster, "scope")


@lru_cache(maxsize=1)
def _device_role_field():
    return "role" if hasattr(Device, "role") else "device_role"


@lru_cache(maxsize=1)
def _device_has_oob_ip():
    return any(f.name == "oob_ip" for f in Device._meta.get_fields())


@lru_cache(maxsize=1)
def _vm_has_site():
    return any(f.name == "site" for f in VirtualMachine._meta.get_fields())


def _ip_str(addr):
    if addr is None:
        return None
    if hasattr(addr, "ip"):
        return str(addr.ip)
    return str(addr).split("/")[0]


def _get_prefer_ipv4():
    try:
        from netbox.config import get_config

        return bool(get_config().PREFER_IPV4)
    except Exception:
        return False


def has_prometheus_sd_config_context(queryset=None):
    """Return True if any active ConfigContext defines the SD key."""
    with _tracer.start_as_current_span("prometheus_sd.config_context_check"):
        return ConfigContext.objects.filter(
            is_active=True,
            data__has_key="prometheus-plugin-prometheus-sd",
        ).exists()


def _build_tag_map(ct_id, batch_ids=None):
    with _tracer.start_as_current_span("prometheus_sd.tag_lookup") as span:
        tag_map = defaultdict(lambda: ([], []))
        qs = TaggedItem.objects.filter(content_type_id=ct_id)
        if batch_ids is not None:
            qs = qs.filter(object_id__in=batch_ids)
        for obj_id, tag_name, tag_slug in qs.order_by("tag__name").values_list(
            "object_id", "tag__name", "tag__slug"
        ):
            names, slugs = tag_map[obj_id]
            names.append(tag_name)
            slugs.append(tag_slug)
        span.set_attribute("tag_count", len(tag_map))
        return tag_map


def _build_service_map(model, ct_id, batch_ids=None):
    with _tracer.start_as_current_span("prometheus_sd.services_lookup") as span:
        svc_map = defaultdict(list)
        if _service_has_parent_gfk():
            qs = Service.objects.filter(parent_object_type_id=ct_id)
            if batch_ids is not None:
                qs = qs.filter(parent_object_id__in=batch_ids)
            rows = qs.values_list("parent_object_id", "name")
        elif model is Device:
            qs = (
                Service.objects.filter(device_id__in=batch_ids)
                if batch_ids is not None
                else Service.objects.filter(device__isnull=False)
            )
            rows = qs.values_list("device_id", "name")
        else:
            qs = (
                Service.objects.filter(virtual_machine_id__in=batch_ids)
                if batch_ids is not None
                else Service.objects.filter(virtual_machine__isnull=False)
            )
            rows = qs.values_list("virtual_machine_id", "name")
        for obj_id, name in rows:
            svc_map[obj_id].append(name)
        span.set_attribute("svc_count", len(svc_map))
        return svc_map


def _build_contact_map(ct_id, batch_ids=None):
    with _tracer.start_as_current_span("prometheus_sd.contacts_lookup") as span:
        contact_map = defaultdict(list)
        filters = {f"{_contact_ct_field()}_id": ct_id}
        if batch_ids is not None:
            filters["object_id__in"] = batch_ids
        rows = ContactAssignment.objects.filter(**filters).values_list(
            "object_id",
            "priority",
            "contact__name",
            "contact__email",
            "contact__comments",
            "role__name",
        )
        for obj_id, priority, c_name, c_email, c_comments, role_name in rows:
            contact_map[obj_id].append(
                (priority, c_name, c_email, c_comments, role_name)
            )
        span.set_attribute("contact_count", len(contact_map))
        return contact_map


def _build_location_path_map():
    """Precompute 'ancestor/.../location/' paths for all Locations."""
    with _tracer.start_as_current_span("prometheus_sd.location_paths") as span:
        raw = {
            loc_id: (parent_id, name)
            for loc_id, parent_id, name in Location.objects.values_list(
                "id", "parent_id", "name"
            )
        }
        path_map = {}

        def resolve(loc_id):
            if loc_id in path_map:
                return path_map[loc_id]
            parts = []
            seen = set()
            curr = loc_id
            while curr is not None and curr in raw and curr not in seen:
                seen.add(curr)
                parent_id, name = raw[curr]
                parts.append(name)
                curr = parent_id
            parts.reverse()
            result = "/".join(parts) + "/" if parts else ""
            path_map[loc_id] = result
            return result

        for loc_id in raw:
            resolve(loc_id)
        span.set_attribute("location_count", len(path_map))
        return path_map


def _populate_cluster_scope_map(scope_map, seen_cluster_ids, cluster_ids):
    """Fetch cluster scope/site metadata for uncached cluster IDs."""
    missing_ids = cluster_ids - seen_cluster_ids
    if not missing_ids:
        return
    seen_cluster_ids.update(missing_ids)
    with _tracer.start_as_current_span("prometheus_sd.cluster_scope") as span:
        if _cluster_has_scope():
            for cluster in Cluster.objects.filter(
                id__in=missing_ids, scope_id__isnull=False
            ).prefetch_related("scope"):
                scope = cluster.scope
                if scope is not None:
                    scope_map[cluster.id] = (
                        scope.name,
                        getattr(scope, "slug", None),
                        scope.__class__.__name__,
                    )
        else:
            for cid, site_name, site_slug in Cluster.objects.filter(
                id__in=missing_ids, site__isnull=False
            ).values_list("id", "site__name", "site__slug"):
                scope_map[cid] = (site_name, site_slug, "Site")
        span.set_attribute("cluster_scope_count", len(missing_ids))


def _apply_contacts(labels, contacts, key_cache):
    for priority, c_name, c_email, c_comments, role_name in contacts:
        prefix = key_cache.get(priority)
        if prefix is None:
            safe_p = LabelDict.promsafestr(str(priority))
            prefix = key_cache[priority] = f"__meta_netbox_contact_{safe_p}_"
        if c_name is not None:
            labels[prefix + "name"] = c_name
        if c_email:
            labels[prefix + "email"] = c_email
        if c_comments:
            labels[prefix + "comments"] = c_comments
        if role_name is not None:
            labels[prefix + "role"] = role_name


def _apply_custom_fields(labels, cf_data, cf_key_cache):
    for k, v in cf_data.items():
        lk = cf_key_cache.get(k)
        if lk is None:
            safe_k = LabelDict.promsafestr(k.lower())
            lk = cf_key_cache[k] = f"__meta_netbox_custom_field_{safe_k}"
        labels[lk] = str(v) if not hasattr(v, "__dict__") else json.dumps(v)


def _apply_cluster_scope(labels, cluster_id, cluster_scope_map):
    scope_info = cluster_scope_map.get(cluster_id)
    if scope_info is None:
        return
    scope_name, scope_slug, scope_cls = scope_info
    if _cluster_has_scope() and scope_slug is not None:
        labels["__meta_netbox_cluster_scope"] = scope_name
        labels["__meta_netbox_cluster_scope_slug"] = scope_slug
    if scope_cls == "Site":
        labels["__meta_netbox_site"] = scope_name
        labels["__meta_netbox_site_slug"] = scope_slug


def _apply_primary_ips(labels, ip4_addr, ip6_addr, prefer_ipv4):
    ip4 = _ip_str(ip4_addr)
    ip6 = _ip_str(ip6_addr)
    primary = (ip4 or ip6) if prefer_ipv4 else (ip6 or ip4)
    if primary is not None:
        labels["__meta_netbox_primary_ip"] = primary
    if ip4 is not None:
        labels["__meta_netbox_primary_ip4"] = ip4
    if ip6 is not None:
        labels["__meta_netbox_primary_ip6"] = ip6


def _expand_local_sd_targets(name, base_labels, local_context_data):
    """Expand a target into 1+ targets from local_context_data SD config."""
    if not isinstance(local_context_data, dict):
        return [{"targets": [name], "labels": base_labels}]

    sd_configs = local_context_data.get("prometheus-plugin-prometheus-sd")
    if sd_configs is None:
        return [{"targets": [name], "labels": base_labels}]

    if not isinstance(sd_configs, list):
        sd_configs = [sd_configs]

    targets = []
    for cfg in sd_configs:
        if not isinstance(cfg, dict) or (
            "port" not in cfg and "metrics_path" not in cfg and "scheme" not in cfg
        ):
            continue
        target = name
        port = cfg.get("port")
        if (
            port
            and isinstance(port, int)
            and not isinstance(port, bool)
            and isinstance(target, str)
        ):
            target += f":{port}"
        labels = base_labels.copy()
        metrics_path = cfg.get("metrics_path")
        if metrics_path and isinstance(metrics_path, str):
            labels["__metrics_path__"] = metrics_path
        scheme = cfg.get("scheme")
        if scheme and isinstance(scheme, str):
            labels["__scheme__"] = scheme
        targets.append({"targets": [target], "labels": labels})

    if not targets:
        return [{"targets": [name], "labels": base_labels}]
    return targets


def _needs_distinct(queryset):
    """Return True only when distinct is set and a multi-valued join exists."""
    if not queryset.query.distinct:
        return False
    for join in queryset.query.alias_map.values():
        join_field = getattr(join, "join_field", None)
        if join_field is None:
            continue
        if getattr(join_field, "one_to_many", False) or getattr(
            join_field, "many_to_many", False
        ):
            return True
    return False


def _iter_batches(queryset, fields, chunk_size, preserve_ordering=False):
    """Stream row-dict batches from a single cursor query with deterministic cleanup."""
    if _needs_distinct(queryset):
        distinct_pks = queryset.order_by().distinct().values("id")
        base_qs = queryset.model.objects.filter(id__in=Subquery(distinct_pks))
        if preserve_ordering:
            base_qs = base_qs.order_by(*queryset.query.order_by)
        else:
            base_qs = base_qs.order_by()
    else:
        base_qs = queryset if preserve_ordering else queryset.order_by()
        if base_qs.query.distinct:
            base_qs = base_qs._chain()
            base_qs.query.distinct = False
            base_qs.query.distinct_fields = ()

    rows_iter = base_qs.values(*fields).iterator(chunk_size=chunk_size)
    try:
        while True:
            batch = list(islice(rows_iter, chunk_size))
            if not batch:
                break
            yield batch
    finally:
        rows_iter.close()


def _empty_json_response():
    response = HttpResponse("[]", content_type="application/json")
    patch_vary_headers(response, ("Accept",))
    return response


def _stream_batches(first_targets, remaining_batches, build_batch_targets):
    try:
        if first_targets:
            yield "[" + json.dumps(
                first_targets, separators=(",", ":"), ensure_ascii=False
            )[1:-1]
            first = False
        else:
            yield "["
            first = True
        for batch in remaining_batches:
            targets = build_batch_targets(batch)
            if not targets:
                continue
            batch_str = json.dumps(
                targets, separators=(",", ":"), ensure_ascii=False
            )[1:-1]
            if not first:
                yield "," + batch_str
            else:
                yield batch_str
                first = False
        yield "]"
    finally:
        remaining_batches.close()


def stream_devices_response(
    queryset, chunk_size=None, preserve_ordering=False
):
    """Stream Prometheus HTTP SD JSON for Device queryset with full label parity."""
    if chunk_size is None:
        chunk_size = DEFAULT_CHUNK_SIZE
    role_field = _device_role_field()
    has_oob_ip = _device_has_oob_ip()
    role_name_key = f"{role_field}__name"
    role_slug_key = f"{role_field}__slug"
    fields = [
        "id",
        "name",
        "status",
        "position",
        "description",
        "custom_field_data",
        "local_context_data",
        "site__name",
        "site__slug",
        "rack__name",
        "location_id",
        "location__name",
        "location__slug",
        role_name_key,
        role_slug_key,
        "device_type__model",
        "device_type__slug",
        "device_type__manufacturer__slug",
        "platform__name",
        "platform__slug",
        "tenant__name",
        "tenant__slug",
        "tenant__group__name",
        "tenant__group__slug",
        "cluster_id",
        "cluster__name",
        "cluster__type__name",
        "cluster__group__name",
        "primary_ip4__address",
        "primary_ip6__address",
    ]
    if has_oob_ip:
        fields.append("oob_ip__address")

    batches = _iter_batches(
        queryset, fields, chunk_size, preserve_ordering=preserve_ordering
    )
    first_batch = next(batches, None)
    if not first_batch:
        batches.close()
        return _empty_json_response()

    ct_id = ContentType.objects.get_for_model(Device).pk
    prefer_ipv4 = _get_prefer_ipv4()
    scoped_ids = (
        [r["id"] for r in first_batch] if len(first_batch) < chunk_size else None
    )
    try:
        tag_map = _build_tag_map(ct_id, scoped_ids)
        svc_map = _build_service_map(Device, ct_id, scoped_ids)
        contact_map = _build_contact_map(ct_id, scoped_ids)
    except Exception:
        batches.close()
        raise
    cluster_scope_map = {}
    seen_cluster_ids = set()
    location_path_map = None
    cf_key_cache = {}
    contact_key_cache = {}

    def build_batch_targets(batch):
        nonlocal location_path_map
        cluster_ids = {r["cluster_id"] for r in batch if r["cluster_id"] is not None}
        if cluster_ids:
            _populate_cluster_scope_map(
                cluster_scope_map, seen_cluster_ids, cluster_ids
            )

        if location_path_map is None and any(
            r["location_id"] is not None for r in batch
        ):
            location_path_map = _build_location_path_map()

        chunk = []
        for r in batch:
            obj_id = r["id"]
            labels = {
                "__meta_netbox_status": r["status"],
                "__meta_netbox_model": "Device",
                "__meta_netbox_name": r["name"],
                "__meta_netbox_id": str(obj_id),
            }

            _apply_primary_ips(
                labels,
                r["primary_ip4__address"],
                r["primary_ip6__address"],
                prefer_ipv4,
            )
            if has_oob_ip and r["oob_ip__address"] is not None:
                labels["__meta_netbox_oob_ip"] = _ip_str(r["oob_ip__address"])

            if r["platform__name"] is not None:
                labels["__meta_netbox_platform"] = r["platform__name"]
                labels["__meta_netbox_platform_slug"] = r["platform__slug"]

            if r["description"]:
                labels["__meta_netbox_description"] = r["description"]

            if r["location_id"] is not None:
                labels["__meta_netbox_location"] = r["location__name"]
                labels["__meta_netbox_location_slug"] = r["location__slug"]

            tags = tag_map.get(obj_id)
            if tags:
                labels["__meta_netbox_tags"] = ",".join(tags[0])
                labels["__meta_netbox_tag_slugs"] = ",".join(tags[1])

            if r["tenant__name"] is not None:
                labels["__meta_netbox_tenant"] = r["tenant__name"]
                labels["__meta_netbox_tenant_slug"] = r["tenant__slug"]
                if r["tenant__group__name"] is not None:
                    labels["__meta_netbox_tenant_group"] = r["tenant__group__name"]
                    labels["__meta_netbox_tenant_group_slug"] = r[
                        "tenant__group__slug"
                    ]

            cluster_id = r["cluster_id"]
            if cluster_id is not None:
                labels["__meta_netbox_cluster"] = r["cluster__name"]
                if r["cluster__group__name"] is not None:
                    labels["__meta_netbox_cluster_group"] = r["cluster__group__name"]
                if r["cluster__type__name"] is not None:
                    labels["__meta_netbox_cluster_type"] = r["cluster__type__name"]
                _apply_cluster_scope(labels, cluster_id, cluster_scope_map)

            # Device site has precedence over cluster site/scope
            if r["site__name"] is not None:
                labels["__meta_netbox_site"] = r["site__name"]
                labels["__meta_netbox_site_slug"] = r["site__slug"]

            svcs = svc_map.get(obj_id)
            if svcs:
                labels["__meta_netbox_services"] = ",".join(svcs)

            contacts = contact_map.get(obj_id)
            if contacts:
                _apply_contacts(labels, contacts, contact_key_cache)

            if r["rack__name"] is not None:
                labels["__meta_netbox_rack"] = r["rack__name"]

            if r["custom_field_data"]:
                _apply_custom_fields(labels, r["custom_field_data"], cf_key_cache)

            if r["position"]:
                labels["__meta_netbox_rack_u_position"] = str(r["position"])

            if r["location_id"] is not None:
                loc_path = location_path_map.get(
                    r["location_id"], f"{r['location__name']}/"
                )
                rack_suffix = r["rack__name"] or ""
                labels["__meta_netbox_full_location"] = (
                    f"{r['site__name']}/{loc_path}{rack_suffix}"
                )

            if r[role_name_key] is not None:
                labels["__meta_netbox_role"] = r[role_name_key]
                labels["__meta_netbox_role_slug"] = r[role_slug_key]

            if r["device_type__model"] is not None:
                labels["__meta_netbox_device_type"] = r["device_type__model"]
                labels["__meta_netbox_device_type_slug"] = r["device_type__slug"]
                if r["device_type__manufacturer__slug"] is not None:
                    labels["__meta_netbox_device_manufacturer"] = r[
                        "device_type__manufacturer__slug"
                    ]

            chunk.extend(
                _expand_local_sd_targets(
                    r["name"], labels, r["local_context_data"]
                )
            )
        return chunk

    try:
        first_targets = build_batch_targets(first_batch)
    except Exception:
        batches.close()
        raise
    response = StreamingHttpResponse(
        _stream_batches(first_targets, batches, build_batch_targets),
        content_type="application/json",
    )
    patch_vary_headers(response, ("Accept",))
    return response


def stream_virtual_machines_response(
    queryset, chunk_size=None, preserve_ordering=False
):
    """Stream Prometheus HTTP SD JSON for VirtualMachine queryset."""
    if chunk_size is None:
        chunk_size = DEFAULT_CHUNK_SIZE
    vm_has_site = _vm_has_site()
    fields = [
        "id",
        "name",
        "status",
        "custom_field_data",
        "local_context_data",
        "role__name",
        "role__slug",
        "platform__name",
        "platform__slug",
        "tenant__name",
        "tenant__slug",
        "tenant__group__name",
        "tenant__group__slug",
        "cluster_id",
        "cluster__name",
        "cluster__type__name",
        "cluster__group__name",
        "primary_ip4__address",
        "primary_ip6__address",
    ]
    if vm_has_site:
        fields.extend(["site__name", "site__slug"])

    batches = _iter_batches(
        queryset, fields, chunk_size, preserve_ordering=preserve_ordering
    )
    first_batch = next(batches, None)
    if not first_batch:
        batches.close()
        return _empty_json_response()

    ct_id = ContentType.objects.get_for_model(VirtualMachine).pk
    prefer_ipv4 = _get_prefer_ipv4()
    scoped_ids = (
        [r["id"] for r in first_batch] if len(first_batch) < chunk_size else None
    )
    tag_map = _build_tag_map(ct_id, scoped_ids)
    svc_map = _build_service_map(VirtualMachine, ct_id, scoped_ids)
    contact_map = _build_contact_map(ct_id, scoped_ids)
    cluster_scope_map = {}
    seen_cluster_ids = set()
    cf_key_cache = {}
    contact_key_cache = {}

    def build_batch_targets(batch):
        cluster_ids = {r["cluster_id"] for r in batch if r["cluster_id"] is not None}
        if cluster_ids:
            _populate_cluster_scope_map(
                cluster_scope_map, seen_cluster_ids, cluster_ids
            )

        chunk = []
        for r in batch:
            obj_id = r["id"]
            labels = {
                "__meta_netbox_status": r["status"],
                "__meta_netbox_model": "VirtualMachine",
                "__meta_netbox_name": r["name"],
                "__meta_netbox_id": str(obj_id),
            }

            _apply_primary_ips(
                labels,
                r["primary_ip4__address"],
                r["primary_ip6__address"],
                prefer_ipv4,
            )

            if r["platform__name"] is not None:
                labels["__meta_netbox_platform"] = r["platform__name"]
                labels["__meta_netbox_platform_slug"] = r["platform__slug"]

            tags = tag_map.get(obj_id)
            if tags:
                labels["__meta_netbox_tags"] = ",".join(tags[0])
                labels["__meta_netbox_tag_slugs"] = ",".join(tags[1])

            if r["tenant__name"] is not None:
                labels["__meta_netbox_tenant"] = r["tenant__name"]
                labels["__meta_netbox_tenant_slug"] = r["tenant__slug"]
                if r["tenant__group__name"] is not None:
                    labels["__meta_netbox_tenant_group"] = r["tenant__group__name"]
                    labels["__meta_netbox_tenant_group_slug"] = r[
                        "tenant__group__slug"
                    ]

            cluster_id = r["cluster_id"]
            if cluster_id is not None:
                labels["__meta_netbox_cluster"] = r["cluster__name"]
                if r["cluster__group__name"] is not None:
                    labels["__meta_netbox_cluster_group"] = r["cluster__group__name"]
                if r["cluster__type__name"] is not None:
                    labels["__meta_netbox_cluster_type"] = r["cluster__type__name"]
                _apply_cluster_scope(labels, cluster_id, cluster_scope_map)

            if vm_has_site and r["site__name"] is not None:
                labels["__meta_netbox_site"] = r["site__name"]
                labels["__meta_netbox_site_slug"] = r["site__slug"]

            svcs = svc_map.get(obj_id)
            if svcs:
                labels["__meta_netbox_services"] = ",".join(svcs)

            contacts = contact_map.get(obj_id)
            if contacts:
                _apply_contacts(labels, contacts, contact_key_cache)

            if r["custom_field_data"]:
                _apply_custom_fields(labels, r["custom_field_data"], cf_key_cache)

            if r["role__name"] is not None:
                labels["__meta_netbox_role"] = r["role__name"]
                labels["__meta_netbox_role_slug"] = r["role__slug"]

            chunk.extend(
                _expand_local_sd_targets(
                    r["name"], labels, r["local_context_data"]
                )
            )
        return chunk

    try:
        first_targets = build_batch_targets(first_batch)
    except Exception:
        batches.close()
        raise
    response = StreamingHttpResponse(
        _stream_batches(first_targets, batches, build_batch_targets),
        content_type="application/json",
    )
    patch_vary_headers(response, ("Accept",))
    return response


def stream_ip_addresses_response(
    queryset, chunk_size=None, preserve_ordering=False
):
    """Stream Prometheus HTTP SD JSON for IPAddress queryset with full label parity."""
    if chunk_size is None:
        chunk_size = DEFAULT_CHUNK_SIZE
    fields = [
        "id",
        "address",
        "status",
        "role",
        "dns_name",
        "custom_field_data",
        "tenant__name",
        "tenant__slug",
        "tenant__group__name",
        "tenant__group__slug",
    ]

    batches = _iter_batches(
        queryset, fields, chunk_size, preserve_ordering=preserve_ordering
    )
    first_batch = next(batches, None)
    if not first_batch:
        batches.close()
        return _empty_json_response()

    ct_id = ContentType.objects.get_for_model(IPAddress).pk
    scoped_ids = (
        [r["id"] for r in first_batch] if len(first_batch) < chunk_size else None
    )
    tag_map = _build_tag_map(ct_id, scoped_ids)
    cf_key_cache = {}

    def build_batch_targets(batch):
        chunk = []
        for r in batch:
            obj_id = r["id"]
            ip = _ip_str(r["address"])
            labels = {
                "__meta_netbox_status": r["status"],
                "__meta_netbox_model": "IPAddress",
                "__meta_netbox_ip": ip,
                "__meta_netbox_id": str(obj_id),
            }
            if r["role"]:
                labels["__meta_netbox_role"] = r["role"]

            tags = tag_map.get(obj_id)
            if tags:
                labels["__meta_netbox_tags"] = ",".join(tags[0])
                labels["__meta_netbox_tag_slugs"] = ",".join(tags[1])

            if r["tenant__name"] is not None:
                labels["__meta_netbox_tenant"] = r["tenant__name"]
                labels["__meta_netbox_tenant_slug"] = r["tenant__slug"]
                if r["tenant__group__name"] is not None:
                    labels["__meta_netbox_tenant_group"] = r["tenant__group__name"]
                    labels["__meta_netbox_tenant_group_slug"] = r[
                        "tenant__group__slug"
                    ]

            if r["custom_field_data"]:
                _apply_custom_fields(labels, r["custom_field_data"], cf_key_cache)

            chunk.append({"targets": [r["dns_name"] or ip], "labels": labels})
        return chunk

    try:
        first_targets = build_batch_targets(first_batch)
    except Exception:
        batches.close()
        raise
    response = StreamingHttpResponse(
        _stream_batches(first_targets, batches, build_batch_targets),
        content_type="application/json",
    )
    patch_vary_headers(response, ("Accept",))
    return response
