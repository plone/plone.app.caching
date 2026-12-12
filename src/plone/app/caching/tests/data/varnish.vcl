# For test_labels_varnish.py: Plone behind a real Varnish, with the rules of
# https://github.com/zestsoftware/plone-varnish
vcl 4.1;

include "plone/client.vcl";
include "plone/protection.vcl";
include "plone/caching.vcl";
include "plone/cache-groups.vcl";

backend plone {
    .host = "host.docker.internal";
    .port = "@PORT@";
}

# No proxy in front of this Varnish.
acl plone_proxies { "192.0.2.1"; }
sub plone_strip_proxies { call plone_strip_proxy; }
acl plone_purge {
    "localhost";
    "10.0.0.0"/8;
    "172.16.0.0"/12;
    "192.168.0.0"/16;
}

sub vcl_recv {
    set req.backend_hint = plone;
    call plone_detect_client_ip;
    call plone_block_junk;
    call plone_groups_recv;
    call plone_recv;
}
sub vcl_hit {
    call plone_groups_hit;
}
sub vcl_backend_fetch {
    call plone_forward_client_ip;
    set bereq.url = "/VirtualHostBase/http/plone.test:80/plone/VirtualHostRoot" + bereq.url;
}
sub vcl_backend_response {
    call plone_groups_backend_response;
    call plone_backend_response;
}
sub vcl_deliver {
    call plone_deliver;
    call plone_groups_deliver;
}
sub vcl_synth {
    call plone_synth;
}
