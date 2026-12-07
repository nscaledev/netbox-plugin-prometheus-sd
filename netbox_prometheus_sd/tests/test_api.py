import json
from types import SimpleNamespace
from unittest.mock import patch

try:
    from users.models import ObjectPermission
    from users.models import User
    from core.models import ObjectType

except ImportError:
    # Fallback for old NetBox versions < 4.0
    from django.contrib.contenttypes.models import ContentType as ObjectType
    from django.contrib.auth.models import User

from django.test import TestCase

from rest_framework.test import APIClient
from rest_framework import status

from dcim.models import Device, DeviceRole, Location, Platform, Region, Site
from extras.models import ConfigContext
from ipam.models import IPAddress, Service
from tenancy.models import Contact, ContactAssignment, ContactRole, Tenant, TenantGroup
from virtualization.models import Cluster, VirtualMachine

from netbox_prometheus_sd.api.serializers import (
    PrometheusDeviceSerializer,
    PrometheusIPAddressSerializer,
    PrometheusServiceSerializer,
    PrometheusVirtualMachineSerializer,
)
from netbox_prometheus_sd.api.streaming import _service_has_parent_gfk

from . import utils


def _load_json(resp):
    raw = resp.getvalue() if getattr(resp, "streaming", False) else resp.content
    return json.loads(raw)


class ApiEndpointTests(TestCase):
    """Test cases for ensuring API endpoint is working properly."""

    def setUp(self):

        self.client = APIClient()

        # Create test user and view permissions
        user = User.objects.create_user("username", "Pas$w0rd")
        obj_perm = ObjectPermission(name="test", actions=["view"])
        obj_perm.save()
        obj_perm.users.add(user)
        obj_perm.object_types.add(
            ObjectType.objects.get(app_label="dcim", model="device")
        )
        obj_perm.object_types.add(
            ObjectType.objects.get(app_label="ipam", model="ipaddress")
        )
        obj_perm.object_types.add(
            ObjectType.objects.get(app_label="ipam", model="service")
        )
        obj_perm.object_types.add(
            ObjectType.objects.get(app_label="virtualization", model="virtualmachine")
        )
        self.client.force_authenticate(user)

    def test_empty_querysets_return_empty_json_array(self):
        """Empty querysets return valid [] with Vary: Accept and without streaming."""
        for path in (
            "/api/plugins/prometheus-sd/devices/",
            "/api/plugins/prometheus-sd/virtual-machines/",
            "/api/plugins/prometheus-sd/ip-addresses/",
        ):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertFalse(getattr(resp, "streaming", False))
            self.assertEqual(resp["Vary"], "Accept")
            self.assertEqual(_load_json(resp), [])

    def test_head_requests_return_200_empty_body(self):
        """HEAD requests return 200 with empty body and Vary: Accept."""
        for path in (
            "/api/plugins/prometheus-sd/devices/",
            "/api/plugins/prometheus-sd/virtual-machines/",
            "/api/plugins/prometheus-sd/ip-addresses/",
        ):
            resp = self.client.head(path)
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertEqual(resp.content, b"")
            self.assertEqual(resp["Vary"], "Accept")

    def test_head_requests_validate_filters(self):
        """HEAD requests with invalid filter params return 400 Bad Request."""
        for path in (
            "/api/plugins/prometheus-sd/devices/?site_id=notanint",
            "/api/plugins/prometheus-sd/virtual-machines/?cluster_id=notanint",
            "/api/plugins/prometheus-sd/ip-addresses/?tenant_id=notanint",
        ):
            resp = self.client.head(path)
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_endpoint_device(self):
        """Ensure device endpoint returns a valid response"""

        for i in range(1, 61):
            utils.build_device_full(f"api-test-{i}.example.com", i)

        resp = self.client.get("/api/plugins/prometheus-sd/devices/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = _load_json(resp)

        self.assertIsNotNone(data[0]["targets"])
        self.assertIsNotNone(data[0]["labels"])
        self.assertEqual(len(data), 60)

    def test_endpoint_device_streaming_parity(self):
        """Streaming device endpoint matches PrometheusDeviceSerializer output."""
        tenant_group = TenantGroup.objects.create(
            name="Infra Group", slug="infra-group"
        )
        tenant = Tenant.objects.create(
            name="Infra Tenant", slug="infra-tenant", group=tenant_group
        )

        device = utils.build_device_full("parity-device-1.example.com", 10)
        parent_loc = device.location
        child_loc = Location.objects.create(
            name="Cage 1", slug="cage-1", site=device.site, parent=parent_loc
        )
        device.location = child_loc
        device.tenant = tenant
        cluster = utils.build_cluster(
            name="PARITY-CL", site_name="Cluster Site", site_slug="cluster-site"
        )
        if hasattr(Cluster, "scope"):
            region = Region.objects.create(name="EMEA", slug="emea")
            cluster.scope = region
            cluster.save()
        device.cluster = cluster
        device.save()

        contact_primary = Contact.objects.create(
            name="NetOps", email="netops@example.com", comments="On-call"
        )
        contact_secondary = Contact.objects.create(
            name="SRE", email="sre@example.com", comments="Escalation"
        )
        owner_role = ContactRole.objects.create(name="Owner", slug="owner")
        backup_role = ContactRole.objects.create(name="Backup", slug="backup")
        ContactAssignment.objects.create(
            object=device, contact=contact_primary, role=owner_role, priority="primary"
        )
        ContactAssignment.objects.create(
            object=device,
            contact=contact_secondary,
            role=backup_role,
            priority="secondary",
        )

        # Also add a minimal device with missing optional FKs
        minimal = utils.build_minimal_device("a-minimal-device.example.com")

        resp = self.client.get("/api/plugins/prometheus-sd/devices/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(getattr(resp, "streaming", False))
        self.assertEqual(resp["Vary"], "Accept")

        streamed = _load_json(resp)
        expected = PrometheusDeviceSerializer(
            Device.objects.filter(pk__in=[device.pk, minimal.pk]).order_by("id"),
            many=True,
        ).data
        self.assertEqual(streamed, expected)

    def test_endpoint_device_prefer_ipv4_parity(self):
        """PREFER_IPV4=True matches primary_ip between streaming and serializer."""
        device = utils.build_device_full("ipv4-pref-device.example.com", 15)

        with patch(
            "netbox.config.get_config",
            return_value=SimpleNamespace(PREFER_IPV4=True),
        ):
            resp = self.client.get("/api/plugins/prometheus-sd/devices/")
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertTrue(getattr(resp, "streaming", False))
            streamed = _load_json(resp)
            expected = PrometheusDeviceSerializer(
                Device.objects.filter(pk=device.pk), many=True
            ).data

        self.assertEqual(streamed, expected)
        self.assertEqual(
            streamed[0]["labels"]["__meta_netbox_primary_ip"], "192.168.0.15"
        )

    def test_endpoint_device_ordering_and_tag_filter(self):
        """Explicit ?ordering=name preserves order and ?tag= avoids duplicates."""
        d_z = utils.build_device_full("z-device.example.com", 30)
        d_a = utils.build_device_full("a-device.example.com", 31)
        d_m = utils.build_minimal_device("m-device.example.com")
        d_z.tags.add("prod", "edge")
        d_a.tags.add("prod", "core")
        d_m.tags.add("staging")

        # Explicit ordering
        resp = self.client.get("/api/plugins/prometheus-sd/devices/?ordering=name")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        names = [item["targets"][0] for item in _load_json(resp)]
        self.assertEqual(
            names,
            ["a-device.example.com", "m-device.example.com", "z-device.example.com"],
        )

        # M2M tag filter (distinct queryset)
        resp_tag = self.client.get("/api/plugins/prometheus-sd/devices/?tag=prod")
        self.assertEqual(resp_tag.status_code, status.HTTP_200_OK)
        self.assertTrue(getattr(resp_tag, "streaming", False))
        tagged = _load_json(resp_tag)
        self.assertEqual(len(tagged), 2)
        expected = PrometheusDeviceSerializer(
            Device.objects.filter(pk__in=[d_z.pk, d_a.pk]).order_by("id"), many=True
        ).data
        self.assertEqual(tagged, expected)

        # Combined M2M filter + non-projected ordering column (DISTINCT + ORDER BY)
        resp_combined = self.client.get(
            "/api/plugins/prometheus-sd/devices/?tag=prod&ordering=created"
        )
        self.assertEqual(resp_combined.status_code, status.HTTP_200_OK)
        self.assertTrue(getattr(resp_combined, "streaming", False))
        combined = _load_json(resp_combined)
        expected_combined = PrometheusDeviceSerializer(
            Device.objects.filter(pk__in=[d_z.pk, d_a.pk]).order_by("created", "id"),
            many=True,
        ).data
        self.assertEqual(combined, expected_combined)

    def test_endpoint_device_multi_chunk_streaming_and_cluster_cache(self):
        """Multi-chunk streaming yields valid JSON and caches cluster scope."""
        cluster = utils.build_cluster(
            name="CHUNK-CL", site_name="Chunk Site", site_slug="chunk-site"
        )
        devices = []
        for i in range(1, 6):
            dev = utils.build_device_full(f"chunk-dev-{i}.example.com", 50 + i)
            dev.cluster = cluster
            dev.save()
            devices.append(dev)

        with (
            patch("netbox_prometheus_sd.api.streaming.DEFAULT_CHUNK_SIZE", 2),
            patch(
                "netbox_prometheus_sd.api.streaming.Cluster.objects.filter",
                wraps=Cluster.objects.filter,
            ) as mock_cluster_filter,
        ):
            resp = self.client.get("/api/plugins/prometheus-sd/devices/")
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertTrue(getattr(resp, "streaming", False))
            streamed = _load_json(resp)

        expected = PrometheusDeviceSerializer(
            Device.objects.filter(pk__in=[d.pk for d in devices]).order_by("id"),
            many=True,
        ).data
        self.assertEqual(len(streamed), 5)
        self.assertEqual(streamed, expected)
        # Cluster scope fetched once on chunk 1 and reused across chunks 2 and 3
        self.assertEqual(mock_cluster_filter.call_count, 1)

    def test_endpoint_device_bool_port_and_none_name(self):
        """Boolean port is ignored and nameless device with port does not crash."""
        dev_bool = utils.build_minimal_device("bool-port-dev.example.com")
        dev_bool.local_context_data = {
            "prometheus-plugin-prometheus-sd": [{"port": True}]
        }
        dev_bool.save()

        dev_none = utils.build_minimal_device(None)
        dev_none.local_context_data = {
            "prometheus-plugin-prometheus-sd": [{"port": 9100}]
        }
        dev_none.save()

        resp = self.client.get("/api/plugins/prometheus-sd/devices/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(getattr(resp, "streaming", False))
        streamed = _load_json(resp)
        expected = PrometheusDeviceSerializer(
            Device.objects.filter(pk__in=[dev_bool.pk, dev_none.pk]).order_by("id"),
            many=True,
        ).data
        self.assertEqual(streamed, expected)
        self.assertEqual(streamed[0]["targets"], ["bool-port-dev.example.com"])
        self.assertEqual(streamed[1]["targets"], [None])

    def test_endpoint_device_local_config_context_streaming(self):
        """Device with local_context_data SD config streams inline with parity."""
        device = utils.build_device_full("cc-device-1.example.com", 20)
        device.local_context_data = {
            "prometheus-plugin-prometheus-sd": [
                {"port": 9100, "metrics_path": "/custom", "scheme": "https"},
                {"port": 9101},
            ]
        }
        device.save()

        resp = self.client.get("/api/plugins/prometheus-sd/devices/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(getattr(resp, "streaming", False))
        data = _load_json(resp)
        expected = PrometheusDeviceSerializer(
            Device.objects.filter(pk=device.pk), many=True
        ).data
        self.assertEqual(len(data), 2)
        self.assertEqual(data, expected)

    def test_endpoint_device_active_vs_inactive_config_context(self):
        """Active ConfigContext falls back to DRF; inactive ConfigContext streams."""
        device = utils.build_device_full("global-cc-device.example.com", 25)
        cc = ConfigContext.objects.create(
            name="sd-context",
            weight=100,
            is_active=False,
            data={"prometheus-plugin-prometheus-sd": [{"port": 9200}]},
        )

        resp_inactive = self.client.get("/api/plugins/prometheus-sd/devices/")
        self.assertEqual(resp_inactive.status_code, status.HTTP_200_OK)
        self.assertTrue(getattr(resp_inactive, "streaming", False))
        self.assertEqual(len(_load_json(resp_inactive)), 1)

        cc.is_active = True
        cc.save()

        resp_active = self.client.get("/api/plugins/prometheus-sd/devices/")
        self.assertEqual(resp_active.status_code, status.HTTP_200_OK)
        self.assertFalse(getattr(resp_active, "streaming", False))
        data = _load_json(resp_active)
        expected = PrometheusDeviceSerializer(
            Device.objects.filter(pk=device.pk), many=True
        ).data
        self.assertEqual(data, expected)

    def test_endpoint_virtual_machine(self):
        """Ensure virtual machine endpoint returns a valid response"""

        for i in range(1, 61):
            utils.build_vm_full(f"api-test-vm-{i}.example.com", i)

        resp = self.client.get("/api/plugins/prometheus-sd/virtual-machines/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = _load_json(resp)

        self.assertIsNotNone(data[0]["targets"])
        self.assertIsNotNone(data[0]["labels"])
        # Full VM contains two entries in the config context, doubling the count
        self.assertEqual(len(data), 120)

    def test_endpoint_virtual_machine_streaming_parity(self):
        """Streaming VM endpoint matches PrometheusVirtualMachineSerializer."""
        tenant_group = TenantGroup.objects.create(name="VM Group", slug="vm-group")
        tenant = Tenant.objects.create(
            name="VM Tenant", slug="vm-tenant", group=tenant_group
        )
        vm = utils.build_minimal_vm("parity-vm-1.example.com")
        vm.platform = Platform.objects.get_or_create(
            name="Ubuntu 22.04", slug="ubuntu-22.04"
        )[0]
        vm.tenant = tenant
        vm.role = DeviceRole.objects.get_or_create(name="VM", slug="vm", vm_role=True)[
            0
        ]
        if hasattr(vm, "site"):
            vm.site = Site.objects.get_or_create(name="VM Site", slug="vm-site")[0]
        vm.primary_ip4 = IPAddress.objects.get_or_create(address="192.168.10.5/24")[0]
        vm.primary_ip6 = IPAddress.objects.get_or_create(
            address="2001:db8:1701::5/64"
        )[0]
        vm.custom_field_data = utils.build_custom_fields()
        vm.tags.add("Tag1", "Tag 2")
        vm.save()

        svc_kwargs = (
            {"parent": vm} if _service_has_parent_gfk() else {"virtual_machine": vm}
        )
        Service.objects.create(name="https", protocol="tcp", ports=[443], **svc_kwargs)
        contact = Contact.objects.create(
            name="VM Ops", email="vmops@example.com", comments="24x7"
        )
        role = ContactRole.objects.create(name="VM Owner", slug="vm-owner")
        ContactAssignment.objects.create(
            object=vm, contact=contact, role=role, priority="primary"
        )

        resp = self.client.get("/api/plugins/prometheus-sd/virtual-machines/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(getattr(resp, "streaming", False))
        self.assertEqual(resp["Vary"], "Accept")

        streamed = _load_json(resp)
        expected = PrometheusVirtualMachineSerializer(
            VirtualMachine.objects.filter(pk=vm.pk), many=True
        ).data
        self.assertEqual(streamed, expected)

    def test_endpoint_ip_address(self):
        """Ensure ip address endpoint returns a valid response"""

        for i in range(1, 61):
            utils.build_full_ip(address=f"10.10.10.{i}/24")

        resp = self.client.get("/api/plugins/prometheus-sd/ip-addresses/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = _load_json(resp)

        self.assertIsNotNone(data[0]["targets"])
        self.assertIsNotNone(data[0]["labels"])
        self.assertEqual(len(data), 60)

    def test_endpoint_ip_address_streaming_parity(self):
        """Streaming IPAddress endpoint matches serializer for IPv4, IPv6, DNS, role."""
        ip4 = utils.build_full_ip(
            address="10.20.30.40/24", dns_name="vip.example.com"
        )
        ip4.role = "vip"
        ip4.save()

        ip6 = utils.build_full_ip(address="2001:db8:abcd::1/64")
        ip6.role = "loopback"
        ip6.save()

        resp = self.client.get("/api/plugins/prometheus-sd/ip-addresses/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(getattr(resp, "streaming", False))
        self.assertEqual(resp["Vary"], "Accept")

        streamed = _load_json(resp)
        expected = PrometheusIPAddressSerializer(
            IPAddress.objects.filter(pk__in=[ip4.pk, ip6.pk]).order_by("id"),
            many=True,
        ).data
        self.assertEqual(streamed, expected)

    def test_endpoint_service(self):
        """Ensure service endpoint returns a valid response"""

        for i in range(1, 61):
            utils.build_vm_full(f"api-test-vm-{i}.example.com", i)

        resp = self.client.get("/api/plugins/prometheus-sd/services/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = _load_json(resp)

        self.assertIsNotNone(data[0]["targets"])
        self.assertIsNotNone(data[0]["labels"])
        self.assertEqual(len(data), 60)

    def test_endpoint_service_device(self):
        """Service endpoint works for Device services with serializer parity."""
        utils.build_device_full("svc-device-1.example.com", 40)

        resp = self.client.get("/api/plugins/prometheus-sd/services/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = _load_json(resp)
        expected = PrometheusServiceSerializer(Service.objects.all(), many=True).data
        self.assertEqual(len(data), 1)
        self.assertEqual(data, expected)
