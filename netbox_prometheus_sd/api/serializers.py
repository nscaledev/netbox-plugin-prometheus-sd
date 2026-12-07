from contextvars import ContextVar

from rest_framework import serializers
from django.db import models
from extras.models import ConfigContext
from virtualization.models import VirtualMachine
from dcim.models import Device
from ipam.models import IPAddress, Service

from netaddr import IPNetwork

from .utils import LabelDict
from . import utils
from .streaming import _build_location_path_map

_location_path_map_var = ContextVar("_location_path_map", default=None)


class SDConfigContextDuplicateSerializer(serializers.ListSerializer):
    def update(self, instance, validated_data):
        raise NotImplementedError("ListSerializer does not support update")

    def to_representation(self, data):
        """
        Override ListSerializer to duplicate config context list into
        "_injected_prometheus_sd_config".
        List of object instances -> List of dicts of primitive datatypes.
        """
        iterable = data.all() if isinstance(data, models.manager.BaseManager) else data
        items = list(iterable)
        if not items:
            return []

        has_global_sd_config = ConfigContext.objects.filter(
            is_active=True,
            data__has_key="prometheus-plugin-prometheus-sd",
        ).exists()

        model = getattr(getattr(self.child, "Meta", None), "model", None)
        has_location_field = model is not None and any(
            f.name == "location" for f in model._meta.get_fields()
        )
        location_path_map = (
            _build_location_path_map()
            if has_location_field
            and any(getattr(item, "location_id", None) is not None for item in items)
            else None
        )
        token = _location_path_map_var.set(location_path_map)

        ret = []
        try:
            for item in items:
                appended = False
                local_ctx = getattr(item, "local_context_data", None)
                if has_global_sd_config or (
                    isinstance(local_ctx, dict)
                    and "prometheus-plugin-prometheus-sd" in local_ctx
                ):
                    prometheus_sd_configs = item.get_config_context().get(
                        "prometheus-plugin-prometheus-sd", []
                    )
                else:
                    prometheus_sd_configs = []

                if not isinstance(prometheus_sd_configs, list):
                    prometheus_sd_configs = [prometheus_sd_configs]

                for prometheus_sd_config in prometheus_sd_configs:
                    if not isinstance(prometheus_sd_config, dict) or (
                        "port" not in prometheus_sd_config
                        and "metrics_path" not in prometheus_sd_config
                        and "scheme" not in prometheus_sd_config
                    ):
                        continue

                    item._injected_prometheus_sd_config = prometheus_sd_config
                    appended = True
                    ret.append(self.child.to_representation(item))

                if not appended:
                    ret.append(self.child.to_representation(item))
        finally:
            _location_path_map_var.reset(token)
        return ret


class PrometheusTargetsMixin:
    def get_targets(self, obj):
        target = obj.name
        prometheus_sd_config = getattr(obj, "_injected_prometheus_sd_config", {})

        port = prometheus_sd_config.get("port", None)
        if (
            port
            and isinstance(port, int)
            and not isinstance(port, bool)
            and isinstance(target, str)
        ):
            target += f":{port}"

        return [target]


class PrometheusDeviceSerializer(serializers.ModelSerializer, PrometheusTargetsMixin):
    """Serialize a device to Prometheus target representation"""

    class Meta:
        model = Device
        fields = ["targets", "labels"]
        list_serializer_class = SDConfigContextDuplicateSerializer

    targets = serializers.SerializerMethodField()
    labels = serializers.SerializerMethodField()

    def get_labels(self, obj):
        labels = LabelDict(
            {
                "status": obj.status,
                "model": obj.__class__.__name__,
                "name": obj.name,
                "id": str(obj.id),
            }
        )

        utils.extract_primary_ip(obj, labels)
        utils.extract_oob_ip(obj, labels)
        utils.extracts_platform(obj, labels)
        utils.extract_description(obj, labels)
        utils.extract_location(obj, labels)
        utils.extract_tags(obj, labels)
        utils.extract_tenant(obj, labels)
        utils.extract_cluster(obj, labels)
        utils.extract_services(obj, labels)
        utils.extract_contacts(obj, labels)
        utils.extract_rack(obj, labels)
        utils.extract_custom_fields(obj, labels)
        utils.extract_rack_u_poistion(obj, labels)

        if hasattr(obj, "location") and obj.location is not None:
            utils.extract_full_location(
                obj, labels, location_path_map=_location_path_map_var.get()
            )

        if hasattr(obj, "role") and obj.role is not None:
            labels["role"] = obj.role.name
            labels["role_slug"] = obj.role.slug
        elif (
            hasattr(obj, "device_role") and obj.device_role is not None
        ):  # netbox <3.6.0
            labels["role"] = obj.device_role.name
            labels["role_slug"] = obj.device_role.slug

        if hasattr(obj, "device_type") and obj.device_type is not None:
            labels["device_type"] = obj.device_type.model
            labels["device_type_slug"] = obj.device_type.slug
            if (
                hasattr(obj.device_type, "manufacturer")
                and obj.device_type.manufacturer is not None
            ):
                labels["device_manufacturer"] = obj.device_type.manufacturer.slug

        labels = labels.get_labels()

        # Those shouldn't have the netbox prefix
        utils.extract_prometheus_sd_config(obj, labels)

        return labels


class PrometheusVirtualMachineSerializer(
    serializers.ModelSerializer, PrometheusTargetsMixin
):
    """Serialize a virtual machine to Prometheus target representation"""

    class Meta:
        model = VirtualMachine
        fields = ["targets", "labels"]
        list_serializer_class = SDConfigContextDuplicateSerializer

    targets = serializers.SerializerMethodField()
    labels = serializers.SerializerMethodField()

    def get_labels(self, obj):
        labels = LabelDict(
            {
                "status": obj.status,
                "model": obj.__class__.__name__,
                "name": obj.name,
                "id": str(obj.id),
            }
        )

        utils.extract_primary_ip(obj, labels)
        utils.extracts_platform(obj, labels)
        utils.extract_tags(obj, labels)
        utils.extract_tenant(obj, labels)
        utils.extract_cluster(obj, labels)
        utils.extract_services(obj, labels)
        utils.extract_contacts(obj, labels)
        utils.extract_custom_fields(obj, labels)

        if hasattr(obj, "location") and obj.location is not None:
            utils.extract_full_location(
                obj, labels, location_path_map=_location_path_map_var.get()
            )

        if hasattr(obj, "role") and obj.role is not None:
            labels["role"] = obj.role.name
            labels["role_slug"] = obj.role.slug

        labels = labels.get_labels()

        # Those shouldn't have the netbox prefix
        utils.extract_prometheus_sd_config(obj, labels)

        return labels


class PrometheusServiceSerializer(serializers.ModelSerializer):
    """Serialize a service to Prometheus target representation"""

    class Meta:
        model = Service
        fields = ["targets", "labels"]

    targets = serializers.SerializerMethodField()
    labels = serializers.SerializerMethodField()

    def get_targets(self, obj):
        return [obj.name]

    def get_labels(self, obj):
        labels = LabelDict({"id": str(obj.id), "name": obj.name, "display": str(obj)})

        utils.extract_service_ips(obj, labels)
        utils.extract_service_ports(obj, labels)
        utils.extract_tags(obj, labels)
        utils.extract_parent(obj, labels)
        utils.extract_custom_fields(obj, labels)

        return labels.get_labels()


class PrometheusIPAddressSerializer(serializers.ModelSerializer):
    """Serialize an IP address to Prometheus target representation"""

    class Meta:
        model = IPAddress
        fields = ["targets", "labels"]

    targets = serializers.SerializerMethodField()
    labels = serializers.SerializerMethodField()

    def extract_ip(self, obj):
        return str(IPNetwork(obj.address).ip)

    def get_targets(self, obj):
        if obj.dns_name:
            return [obj.dns_name]

        return [self.extract_ip(obj)]

    def get_labels(self, obj):
        """Get IP address labels"""
        labels = LabelDict(
            {
                "status": obj.status,
                "model": obj.__class__.__name__,
                "ip": self.extract_ip(obj),
                "id": str(obj.id),
            }
        )
        if obj.role:
            labels["role"] = obj.role

        utils.extract_tags(obj, labels)
        utils.extract_tenant(obj, labels)
        utils.extract_custom_fields(obj, labels)

        return labels.get_labels()
