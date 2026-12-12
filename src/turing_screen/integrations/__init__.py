"""External integrations (Home Assistant MQTT Discovery, etc.)."""

from .mqtt_ha import MqttHaBridge, build_discovery_messages, extract_json_path

__all__ = ["MqttHaBridge", "build_discovery_messages", "extract_json_path"]
