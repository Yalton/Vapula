# The throwaway "fresh Debian 12 host" of the clean-install smoke test
# (clean_install.sh). Only what a newly provisioned Debian VM already has:
# systemd as PID 1, sshd and sudo. Everything controller/README.md tells the
# operator to install (git, jq, python3, iptables, Docker, uv, bd, the fleet
# account and its sudoers file) is left to prepare_host.sh, which follows the
# README at run time.
#
# Run it privileged with a private cgroup namespace on a cgroup v2 host, with
# /var/lib/docker and /var/lib/containerd on volumes (Docker's containerd image
# store keeps its overlayfs snapshots in the latter, and overlayfs cannot stack
# on this container's own overlay root): the fleet needs its own Docker
# daemon, so this container runs Docker inside it (docker-in-docker).
FROM debian:12

ENV container=docker
# The mask list: units a container cannot or need not run.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       systemd systemd-sysv dbus libpam-systemd openssh-server sudo ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && systemctl mask getty.target console-getty.service systemd-firstboot.service \
       systemd-udevd.service systemd-udev-trigger.service systemd-modules-load.service \
       sys-kernel-config.mount sys-kernel-debug.mount sys-kernel-tracing.mount \
    && systemctl enable ssh.service \
    && sed -i 's/^#\?PasswordAuthentication .*/PasswordAuthentication no/' /etc/ssh/sshd_config

STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
