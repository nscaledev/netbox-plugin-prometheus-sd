from ipam.models import IPAddress, Service
from virtualization.models import VirtualMachine
from dcim.models.devices import Device


try:  # Netbox >= 3.5
    from netbox.api.viewsets import BaseViewSet
    from netbox.api.viewsets.mixins import CustomFieldsMixin
    from rest_framework.mixins import ListModelMixin

    # Netbox MosdelViewSet with list only
    class NetboxPrometheusSDModelViewSet(
        CustomFieldsMixin, ListModelMixin, BaseViewSet
    ):
        pass

except ImportError:
    try:  # 3.2 >= Netbox < 3.5
        from netbox.api.viewsets import (
            NetBoxModelViewSet as NetboxPrometheusSDModelViewSet,
        )
    except ImportError:  # Netbox < 3.2
        from extras.api.views import (
            CustomFieldModelViewSet as NetboxPrometheusSDModelViewSet,
        )

# Filtersets have been renamed, we support both
# https://github.com/netbox-community/netbox/commit/1024782b9e0abb48f6da65f8248741227d53dbed#diff-d9224204dab475bbe888868c02235b8ef10f07c9201c45c90804d395dc161c40
try:
    from ipam.filtersets import IPAddressFilterSet
    from virtualization.filtersets import VirtualMachineFilterSet
except ImportError:
    from ipam.filters import IPAddressFilterSet
    from virtualization.filters import VirtualMachineFilterSet


from django.http import HttpResponse
from django.utils.cache import patch_vary_headers
from rest_framework.response import Response

from ..filtersets import ServiceFilterSet, DeviceFilterSet
from .serializers import (
    PrometheusIPAddressSerializer,
    PrometheusDeviceSerializer,
    PrometheusVirtualMachineSerializer,
    PrometheusServiceSerializer,
)
from .streaming import (
    _cluster_has_scope,
    _device_has_oob_ip,
    _device_role_field,
    _service_has_parent_gfk,
    _vm_has_site,
    has_prometheus_sd_config_context,
    stream_devices_response,
    stream_ip_addresses_response,
    stream_virtual_machines_response,
)


def _cluster_scope_prefetch():
    return "cluster__scope" if _cluster_has_scope() else "cluster__site"


def _head_json_response():
    response = HttpResponse(b"", content_type="application/json")
    patch_vary_headers(response, ("Accept",))
    return response


class ServiceViewSet(NetboxPrometheusSDModelViewSet):
    queryset = Service.objects.all()
    filterset_class = ServiceFilterSet
    serializer_class = PrometheusServiceSerializer
    pagination_class = None

    def get_queryset(self):
        queryset = super().get_queryset()
        if _service_has_parent_gfk():
            return queryset.prefetch_related(
                "parent",
                "ipaddresses",
                "tags",
            )
        cluster_scope = _cluster_scope_prefetch()
        prefetches = [
            "device__primary_ip4",
            "device__primary_ip6",
            "device__tenant__group",
            "device__cluster__group",
            "device__cluster__type",
            f"device__{cluster_scope}",
            "device__site",
            "device__contacts__contact",
            "device__contacts__role",
            "virtual_machine__primary_ip4",
            "virtual_machine__primary_ip6",
            "virtual_machine__tenant__group",
            "virtual_machine__cluster__group",
            "virtual_machine__cluster__type",
            f"virtual_machine__{cluster_scope}",
            "virtual_machine__contacts__contact",
            "virtual_machine__contacts__role",
            "ipaddresses",
            "tags",
        ]
        if _vm_has_site():
            prefetches.append("virtual_machine__site")
        if _device_has_oob_ip():
            prefetches.append("device__oob_ip")
        return queryset.prefetch_related(*prefetches)


class VirtualMachineViewSet(NetboxPrometheusSDModelViewSet):
    queryset = VirtualMachine.objects.all()
    filterset_class = VirtualMachineFilterSet
    serializer_class = PrometheusVirtualMachineSerializer
    pagination_class = None

    def _get_fallback_prefetches(self):
        prefetches = [
            _cluster_scope_prefetch(),
            "cluster__group",
            "cluster__type",
            "role",
            "tenant__group",
            "platform",
            "primary_ip4",
            "primary_ip6",
            "tags",
            "services",
            "contacts__contact",
            "contacts__role",
        ]
        if _vm_has_site():
            prefetches.append("site")
        return prefetches

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        if request.method == "HEAD":
            return _head_json_response()
        if not has_prometheus_sd_config_context():
            preserve_ordering = bool(request.query_params.get("ordering"))
            return stream_virtual_machines_response(
                queryset, preserve_ordering=preserve_ordering
            )
        queryset = queryset.prefetch_related(*self._get_fallback_prefetches())
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)


class DeviceViewSet(NetboxPrometheusSDModelViewSet):
    queryset = Device.objects.all()
    filterset_class = DeviceFilterSet
    serializer_class = PrometheusDeviceSerializer
    pagination_class = None

    def _get_fallback_prefetches(self):
        prefetches = [
            "device_type__manufacturer",
            _device_role_field(),
            "tenant__group",
            "platform",
            "site",
            "location",
            "rack",
            "parent_bay",
            "virtual_chassis__master",
            "primary_ip4__nat_outside",
            "primary_ip6__nat_outside",
            "tags",
            "cluster__group",
            "cluster__type",
            _cluster_scope_prefetch(),
            "services",
            "contacts__contact",
            "contacts__role",
        ]
        if _device_has_oob_ip():
            prefetches.append("oob_ip")
        return prefetches

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        if request.method == "HEAD":
            return _head_json_response()
        if not has_prometheus_sd_config_context():
            preserve_ordering = bool(request.query_params.get("ordering"))
            return stream_devices_response(
                queryset, preserve_ordering=preserve_ordering
            )
        queryset = queryset.prefetch_related(*self._get_fallback_prefetches())
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)


class IPAddressViewSet(NetboxPrometheusSDModelViewSet):
    queryset = IPAddress.objects.all()
    serializer_class = PrometheusIPAddressSerializer
    filterset_class = IPAddressFilterSet
    pagination_class = None

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        if request.method == "HEAD":
            return _head_json_response()
        preserve_ordering = bool(request.query_params.get("ordering"))
        return stream_ip_addresses_response(
            queryset, preserve_ordering=preserve_ordering
        )
