from django.test import TestCase
from ipam.models import Service
from tenancy.models import Tenant

from .utils import build_minimal_device, build_minimal_vm
from ..api.serializers import PrometheusServiceSerializer
from ..api.views import ServiceViewSet
from ..filtersets import ServiceFilterSet


class Service47CompatibilityTests(TestCase):
    def test_generic_parent_port_filters_and_labels(self):
        if not hasattr(Service, "port_mappings"):
            self.skipTest("Generic service parents are introduced in NetBox 4.7")
        tenant = Tenant.objects.create(
            name="Service compatibility", slug="service-compatibility"
        )
        other = Tenant.objects.create(
            name="Other service tenant", slug="other-service-tenant"
        )
        device = build_minimal_device("service-compat-device")
        vm = build_minimal_vm("service-compat-vm")
        device.tenant = tenant
        device.save()
        vm.tenant = other
        vm.save()
        service = Service.objects.create(
            parent=device,
            name="mixed-protocol",
            port_mappings=["tcp/9100", "udp/53", "tcp/53"],
        )
        Service.objects.create(parent=vm, name="ssh", port_mappings=["tcp/22"])
        self.assertEqual(
            list(
                ServiceFilterSet({"tenant_id": [tenant.pk]}, Service.objects.all()).qs
            ),
            [service],
        )
        self.assertEqual(
            list(ServiceFilterSet({"tenant": [tenant.slug]}, Service.objects.all()).qs),
            [service],
        )
        self.assertEqual(
            list(ServiceFilterSet({"ports": "9100"}, Service.objects.all()).qs),
            [service],
        )
        self.assertEqual(
            list(ServiceFilterSet({"ports": "53"}, Service.objects.all()).qs),
            [service],
        )
        self.assertEqual(
            ServiceFilterSet({"ports": "1234"}, Service.objects.all()).qs.count(), 0
        )
        queryset = ServiceViewSet.queryset.filter(pk=service.pk)
        payload = PrometheusServiceSerializer(queryset, many=True).data[0]
        self.assertEqual(payload["labels"]["__meta_netbox_ports"], "9100,53")
        self.assertEqual(
            payload["labels"]["__meta_netbox_port_mappings"], "tcp/9100,udp/53,tcp/53"
        )
        self.assertEqual(payload["labels"]["__meta_netbox_parent"], device.name)
