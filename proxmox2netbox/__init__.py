from netbox.plugins import PluginConfig


class Proxmox2NetBoxConfig(PluginConfig):
    name = "proxmox2netbox"
    verbose_name = "Proxmox2NetBox"
    description = "Integrates Proxmox and Netbox"
    version = "1.2.12+fork.1"
    author = "Patrick Wulff Lind"
    author_email = "mail@patricklind.dk"
    min_version = "4.2.0"
    max_version = "4.99.99"
    base_url = "proxmox2netbox"
    required_settings = []
    default_settings = {
        "delete_removed_vms": False,
    }

    def ready(self):
        super().ready()
        from . import jobs  # noqa: F401


config = Proxmox2NetBoxConfig
