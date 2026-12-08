"""Make libomtnet's Linux discovery (Avahi mDNS) optional.

Upstream calls avahi_entry_group_new / avahi_service_browser_new / avahi_service_resolver_new
even when avahi_client_new failed (no avahi-daemon reachable, e.g. inside a container), and
avahi asserts on a NULL client, which aborts the whole process. With this patch OMT senders
and receivers still work by direct address (omt://host:port) when there is no daemon, and
announce themselves via mDNS when there is one.

Usage: python3 patch_libomtnet.py /path/to/libomtnet
Fails loudly if upstream changed so the patch no longer applies."""
import pathlib
import sys

p = pathlib.Path(sys.argv[1]) / "src" / "linux" / "OMTDiscoveryAvahi.cs"
s = p.read_text(encoding="utf-8-sig")


def rep(old, new):
    global s
    n = s.count(old)
    if n < 1:
        sys.exit(f"patch_libomtnet: pattern not found in {p}: {old!r}")
    s = s.replace(old, new)


rep('OMTLogging.Write("Failure creating client: " + hr, "OMTDiscoveryAvahi");',
    'OMTLogging.Write("Failure creating client: " + hr, "OMTDiscoveryAvahi"); return;')
rep("AvahiClient.avahi_entry_group_new(client,",
    "client == IntPtr.Zero ? IntPtr.Zero : AvahiClient.avahi_entry_group_new(client,")
rep("AvahiClient.avahi_service_resolver_new(client",
    "client == IntPtr.Zero ? IntPtr.Zero : AvahiClient.avahi_service_resolver_new(client")
p.write_text(s, encoding="utf-8")
print("patch_libomtnet: Avahi discovery made optional in", p)
