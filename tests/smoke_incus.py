#!/usr/bin/env python3
"""Opt-in real-VM regression scenario for ./vm (Incus-backed).

Requires: a non-root user with local Incus admin access, Incus >= 7.0.2,
a working VM backend, and the INCUS_STORAGE_POOL/INCUS_NETWORK resources
created outside this script (the plan suggests omp-smoke-pool/omp-smoke-br).

Never mounts or modifies the real ~/.omp or any real project tree: all
shares live under a fresh temporary fixture HOME.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

VM = Path(__file__).resolve().parent.parent / "vm"
REAL_HOME = Path.home()
INCUS = shutil.which("incus")
FAILURES = []
KEEP = False


def incus_argv(*args):
    return [INCUS, "--force-local", "--project", "default", *[str(a) for a in args]]


def incus(*args, check=True):
    return subprocess.run(incus_argv(*args), capture_output=True, text=True,
                          check=False if not check else True)


def incus_json(*args, check=True):
    proc = incus(*args, check=check)
    return json.loads(proc.stdout)


class Skip(Exception):
    pass


def check(label, ok, detail=""):
    if ok:
        print(f"ok   - {label}")
    else:
        print(f"FAIL - {label} {detail}")
        FAILURES.append(label)
    return ok


def expect_fail(label, proc, allowed=(1, 2)):
    check(label, proc.returncode in allowed,
          f"(exit={proc.returncode} out={proc.stdout!r} err={proc.stderr!r})")


class Fixture:
    def __init__(self):
        self.base = Path(tempfile.mkdtemp(prefix="omp-vm-smoke-"))
        self.home = self.base / "home"
        self.state = self.base / "state"
        self.share_home = self.base / "omp-home"
        self.projects = self.base / "projects"
        # project basename contains a space and a single quote on purpose
        self.project = self.projects / "my proj'x"
        self.vm_name = f"omp-smoke-{uuid.uuid4().hex[:8]}"
        for d in (self.home, self.state, self.share_home / ".omp",
                  self.home / ".ssh", self.project):
            d.mkdir(parents=True)
        (self.home / ".ssh" / "known_hosts").write_text(
            "# smoke fixture\n")
        (self.share_home / ".omp" / "host-marker").write_text("host\n")
        (self.project / "hello.txt").write_text("hello host\n")
        self.real_incus_conf = os.environ.get(
            "INCUS_CONF") or str(REAL_HOME / ".config" / "incus")
        self.keep = False

    def env(self, **extra):
        env = dict(os.environ)
        env.update(
            HOME=str(self.share_home),
            XDG_STATE_HOME=str(self.state),
            INCUS_CONF=self.real_incus_conf,
            VM_NAME=self.vm_name,
            VM_MEM="4096",
            VM_CPUS="2",
            PROJECTS_DIR=str(self.project),
        )
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def vm(self, args, *, expect=0, env=None, timeout=1500, run=False):
        full_env = self.env(**(env or {}))
        if run:
            return subprocess.run([str(VM), *map(str, args)], env=full_env,
                                  timeout=timeout)
        proc = subprocess.run([str(VM), *map(str, args)], env=full_env,
                              capture_output=True, text=True, timeout=timeout)
        if expect is not None and proc.returncode != expect:
            raise AssertionError(
                f"./vm {' '.join(map(str, args))} exited "
                f"{proc.returncode} (want {expect}):\n{proc.stdout}\n"
                f"{proc.stderr}"
            )
        return proc

    def ssh(self, command, *, env=None, expect=None, x11=False):
        args = ["ssh"] + (["-Y"] if x11 else []) + ["--"] + list(command)
        return self.vm(args, expect=None, env=env)

    def guest(self, script, *, env=None, expect=0):
        """Run a remote command string through bash -lc with argv boundaries."""
        proc = self.ssh([shlex.join(["bash", "-lc", script])], env=env)
        if expect is not None and proc.returncode != expect:
            raise AssertionError(
                f"guest script failed ({proc.returncode}): {script}\n"
                f"{proc.stdout}{proc.stderr}"
            )
        return proc

    def state_dir(self):
        import hashlib
        repo_id = hashlib.sha256(str(VM.parent).encode()).hexdigest()[:16]
        return self.state / "omp-vm" / repo_id / self.vm_name

    def destroy(self):
        self.vm(["destroy", "--yes"], expect=None)

    def cleanup(self):
        if self.keep:
            return
        try:
            self.destroy()
        finally:
            shutil.rmtree(self.base, ignore_errors=True)


def step_input_validation(fx):
    """1: invalid inputs must fail before any instance exists."""
    before = incus_json("list", "--format", "json")
    expect_fail("missing PROJECTS_DIR rejected",
                fx.vm(["up"], env={"PROJECTS_DIR": ""}, expect=None))
    expect_fail("nonexistent PROJECTS_DIR rejected",
                fx.vm(["up"], env={"PROJECTS_DIR": str(fx.projects / "nope")},
                      expect=None))
    expect_fail("overlapping project share rejected",
                fx.vm(["up"], env={"PROJECTS_DIR": str(fx.share_home / ".omp")},
                      expect=None))
    expect_fail("share overlapping state root rejected",
                fx.vm(["up"], env={"PROJECTS_DIR": str(fx.state)},
                      expect=None))
    expect_fail("invalid VM_MEM rejected",
                fx.vm(["up"], env={"VM_MEM": "0"}, expect=None))
    expect_fail("invalid VM_CPUS rejected",
                fx.vm(["up"], env={"VM_CPUS": "-2"}, expect=None))
    expect_fail("invalid VM_DISK rejected",
                fx.vm(["up"], env={"VM_DISK": "0"}, expect=None))
    after = incus_json("list", "--format", "json")
    check("no instance created by failed validations",
          [i["name"] for i in after] == [i["name"] for i in before])


def step_first_up(fx):
    """2: first up creates the VM with the expected contract."""
    fx.vm(["up"])
    inst = incus_json("list", fx.vm_name, "--format", "json")[0]
    check("type virtual-machine", inst["type"] == "virtual-machine")
    check("state Running", inst["status"] == "Running")
    owner = inst["config"]["user.omp-vm.owner"]
    check("owner token present", len(owner) == 32)
    check("provisioned true",
          inst["config"].get("user.omp-vm.provisioned") == "true")
    check("debian 13 guest", "13" in
          fx.guest("grep -o PRETTY_NAME=.* /etc/os-release").stdout)
    check("dev uid/gid 1000",
          fx.guest("id -u dev && id -g dev").stdout.split() ==
          ["1000", "1000"])
    want = f"uid {os.getuid()} 1000\ngid {os.getgid()} 1000"
    cfg = json.loads(subprocess.run(
        [INCUS, "--force-local", "query",
         f"/1.0/instances/{fx.vm_name}?expanded=true"],
        capture_output=True, text=True).stdout)
    check("exact two-line raw.idmap", cfg["config"].get("raw.idmap") == want,
          f"(got {cfg['config'].get('raw.idmap')!r})")
    check("root disk size defaults to 150GiB",
          cfg["devices"]["root"].get("size") == "150GiB",
          f"(got {cfg['devices']['root'].get('size')!r})")
    for target in (f"/home/dev/{fx.project.name}", "/home/dev/.omp"):
        out = fx.guest(shlex.join(["findmnt", "-nP", "-o", "FSTYPE",
                                   "-T", target])).stdout
        check(f"virtiofs mount {target}", "virtiofs" in out, f"(got {out!r})")
    state = json.loads((fx.state_dir() / "state.json").read_text())
    alias = f"omp-base-{state['owner_id']}"
    imgs = incus_json("image", "list", "--format", "json")
    match = [i for i in imgs if alias in [a["name"] for a in i["aliases"]]]
    check("alias exists, no auto-update",
          match and all(not a.get("auto_update", False)
                        for i in match for a in i["aliases"]))
    check("recorded fingerprint matches alias image",
          match and match[0]["fingerprint"] == state["image_fingerprint"])


def ssh_run(fx, *cmd, expect=None):
    return fx.ssh(list(cmd), expect=expect)


def step_mapping(fx):
    """3: mapped-file round trips and the unmapped-root boundary."""
    guest_proj = f"/home/dev/{fx.project.name}"
    fx.guest(f"echo guest1 > {shlex.quote(guest_proj + '/mapped.txt')} && "
             f"mv {shlex.quote(guest_proj + '/mapped.txt')} "
             f"{shlex.quote(guest_proj + '/renamed.txt')}")
    host_file = fx.project / "renamed.txt"
    check("guest write visible on host",
          host_file.read_text() == "guest1\n")
    st = host_file.stat()
    check("host ownership equals caller",
          st.st_uid == os.getuid() and st.st_gid == os.getgid(),
          f"(got {st.st_uid}:{st.st_gid})")
    (fx.project / "host-edit.txt").write_text("host side\n")
    check("host edit visible in guest",
          "host side" in fx.guest(
              f"cat {shlex.quote(guest_proj + '/host-edit.txt')}").stdout)
    fx.guest(f"rm {shlex.quote(guest_proj + '/host-edit.txt')}")
    check("guest deletion removes host file", not (fx.project /
                                                   "host-edit.txt").exists())
    fx.guest("echo omp-share > /home/dev/.omp/guest-marker")
    check("independent .omp share write",
          (fx.share_home / ".omp" / "guest-marker").read_text() ==
          "omp-share\n")
    for share in (guest_proj, "/home/dev/.omp"):
        proc = incus("exec", fx.vm_name, "--", "touch",
                     share + "/root-write-attempt", check=False)
        host_attempts = list(fx.project.glob("root-write-attempt")) + \
            list((fx.share_home / ".omp").glob("root-write-attempt"))
        check(f"root cannot write into {share}",
              proc.returncode != 0 and not host_attempts,
              f"(rc={proc.returncode})")
def step_ssh(fx):
    """4: SSH exit-code and host-key trust semantics."""
    proc = fx.ssh(["id", "-u"])
    check("ssh id -u returns 1000", proc.returncode == 0 and
          proc.stdout.strip() == "1000", f"({proc.stdout!r}{proc.stderr!r})")
    proc = fx.ssh(["exit 23"])
    check("ssh propagates remote exit code", proc.returncode == 23,
          f"(got {proc.returncode})")
    kh = fx.state_dir() / "known_hosts"
    original = kh.read_text()
    lines = original.splitlines()
    tampered = [(alias_line_broken(ln) if ln.startswith("omp-") else ln)
                for ln in lines]
    kh.write_text("\n".join(tampered) + "\n")
    proc = fx.ssh(["id", "-u"])
    check("wrong host key is rejected", proc.returncode != 0)
    fx.vm(["up"])
    check("trusted refresh restores access",
          (fx.state_dir() / "known_hosts").read_text().splitlines() ==
          original.splitlines())
    proc = fx.ssh(["id", "-u"])
    check("ssh works again after up refresh", proc.returncode == 0 and
          proc.stdout.strip() == "1000")


def alias_line_broken(line):
    parts = line.split(" ")
    parts[1] = "AAAA" + "A" * (len(parts[1]) - 4 if len(parts[1]) > 4 else 0)
    return " ".join(parts)


def step_toolchain(fx):
    """5: pinned Bun/OMP/Nix from the guest home and login shell."""
    out = fx.guest('"$HOME/.bun/bin/bun" --version').stdout.strip()
    check("bun 1.4.2", out == "1.4.2", f"(got {out!r})")
    out = fx.guest('"$HOME/.bun/bin/omp" --version',
                   expect=None).stdout
    check("omp 18.2.6", "18.2.6" in out, f"(got {out!r})")
    out = fx.guest("nix --extra-experimental-features nix-command eval "
                   "--expr '1 + 1'").stdout.strip()
    check("nix eval 1+1 = 2", out == "2", f"(got {out!r})")


def step_podman(fx):
    """6: rootless podman with the mapped identity writing to the share."""
    for unit in ("dbus.socket", "podman.socket"):
        out = fx.guest(f"systemctl --user is-active {unit}").stdout.strip()
        check(f"{unit} active", out == "active", f"(got {out!r})")
    out = fx.guest("podman info --format "
                   "'{{.Host.CgroupManager}}'").stdout.strip()
    check("cgroup manager systemd", out == "systemd", f"(got {out!r})")
    guest_proj = f"/home/dev/{fx.project.name}"
    proc = fx.guest(f"podman run --rm -v {shlex.quote(guest_proj)}:/work "
                    "docker.io/library/debian:13-slim sh -c "
                    "'printf container > /work/container-marker'",
                    expect=None)
    marker = fx.project / "container-marker"
    check("rootless podman writes mapped marker",
          proc.returncode == 0 and marker.exists() and
          marker.read_text() == "container",
          f"(rc={proc.returncode} err={proc.stderr[-400:] if proc.stderr else ''})")
    if marker.exists():
        st = marker.stat()
        check("container marker owned by caller",
              st.st_uid == os.getuid() and st.st_gid == os.getgid(),
              f"(got {st.st_uid}:{st.st_gid})")


def vm_uuid(fx):
    return incus("config", "get", fx.vm_name, "volatile.uuid",
                 check=False).stdout.strip()


def step_idempotence(fx):
    """7: repeated lifecycle operations preserve state and hooks."""
    fx.guest("echo smoke-sentinel > $HOME/.omp-vm-sentinel")
    uuid0 = vm_uuid(fx)
    fx.vm(["up"])
    check("uuid preserved by repeated up", vm_uuid(fx) == uuid0)
    check("sentinel preserved", "smoke-sentinel" in
          fx.guest("cat $HOME/.omp-vm-sentinel").stdout)
    fx.vm(["provision"])
    check("uuid preserved by reprovision", vm_uuid(fx) == uuid0)
    check("sentinel preserved after reprovision", "smoke-sentinel" in
          fx.guest("cat $HOME/.omp-vm-sentinel").stdout)
    dup = fx.guest("grep -c 'exec tmux new-session' ~/.bashrc").stdout.strip()
    check("single tmux hook", dup == "1", f"(got {dup})")
    dup = fx.guest("grep -c 'direnv hook bash' ~/.bashrc").stdout.strip()
    check("single direnv hook", dup == "1", f"(got {dup})")
    dup = fx.guest("grep -c __ETC_PROFILE_NIX_SOURCED ~/.tmux.conf").stdout.strip()
    check("single tmux nix guard", dup == "1", f"(got {dup})")
    st = (fx.project / "renamed.txt").stat()
    check("host ownership unchanged by reprovision",
          st.st_uid == os.getuid() and st.st_gid == os.getgid())
    fx.vm(["halt"])
    fx.vm(["up"])
    check("uuid preserved by halt/up", vm_uuid(fx) == uuid0)
    check("sentinel preserved by halt/up", "smoke-sentinel" in
          fx.guest("cat $HOME/.omp-vm-sentinel").stdout)


def step_guards(fx):
    """8: ownership and device-drift guards against real mutations."""
    token = json.loads((fx.state_dir() / "state.json").read_text())["owner_id"]
    incus("config", "set", fx.vm_name, "user.omp-vm.owner",
          "0" * 32, check=False)
    for args in (["halt"], ["provision"], ["ssh", "--", "true"],
                 ["destroy", "--yes"]):
        expect_fail(f"alien token blocks {' '.join(args)}",
                    fx.vm(args, expect=None))
    check("alien-token instance intact",
          incus_json("list", fx.vm_name, "--format", "json"))
    incus("config", "set", fx.vm_name, "user.omp-vm.owner", token,
          check=False)
    fx.vm(["halt"])
    incus("config", "set", fx.vm_name, "raw.idmap", "uid 0 0", check=False)
    expect_fail("bad raw.idmap blocks up before start",
                fx.vm(["up"], expect=None))
    check("instance still stopped after idmap refusal",
          incus_json("list", fx.vm_name, "--format", "json")[0]["status"] ==
          "Stopped")
    want = f"uid {os.getuid()} 1000\ngid {os.getgid()} 1000"
    incus("config", "set", fx.vm_name, "raw.idmap", want, check=False)
    other = fx.base / "other-source"
    other.mkdir(exist_ok=True)
    fx.vm(["up"])
    fx.vm(["halt"])
    saved = str(fx.project)
    incus("config", "device", "set", fx.vm_name, "projects", f"source={other}")
    expect_fail("projects source drift blocks up",
                fx.vm(["up"], expect=None))
    incus("config", "device", "set", fx.vm_name, "projects", f"source={saved}")
    fx.vm(["up"])
    check("restored config starts normally",
          incus_json("list", fx.vm_name, "--format", "json")[0]["status"] ==
          "Running")


def step_destroy_recreate(fx):
    """9: destroy/recreate keeps pin, shares and trust channel."""
    uuid0 = vm_uuid(fx)
    state0 = json.loads((fx.state_dir() / "state.json").read_text())
    (fx.project / "survivor.txt").write_text("still here\n")
    fx.vm(["destroy", "--yes"])
    check("instance gone", not incus_json("list", fx.vm_name,
                                          "--format", "json"))
    check("key/state retained", (fx.state_dir() / "id_ed25519").exists())
    imgs = incus_json("image", "list", "--format", "json")
    check("alias/image retained",
          any(f"omp-base-{state0['owner_id']}" in [a["name"] for a in
              i["aliases"]] for i in imgs))
    fx.vm(["up"], timeout=1800)
    check("uuid changed", vm_uuid(fx) != uuid0)
    state1 = json.loads((fx.state_dir() / "state.json").read_text())
    check("fingerprint unchanged",
          state1["image_fingerprint"] == state0["image_fingerprint"])
    check("project contents survive",
          (fx.project / "survivor.txt").read_text() == "still here\n")
    proc = fx.ssh(["id", "-u"])
    check("ssh trusts recreated host key", proc.returncode == 0 and
          proc.stdout.strip() == "1000", proc.stderr[-300:])
    fx.keep = True  # final destroy handled in main cleanup


def main():
    if os.geteuid() == 0:
        sys.exit("smoke: must run as a non-root user")
    if not INCUS:
        sys.exit("smoke: the incus client is required")
    if not subprocess.run([INCUS, "--force-local", "query", "/1.0"],
                          capture_output=True).returncode == 0:
        sys.exit("smoke: local Incus daemon is unreachable")
    pool = os.environ.get("INCUS_STORAGE_POOL", "default")
    net = os.environ.get("INCUS_NETWORK", "incusbr0")
    pools = [p["name"] for p in
             incus_json("storage", "list", "--format", "json")]
    if pool not in pools:
        sys.exit(f"smoke: storage pool {pool!r} missing; create it outside "
                 "this runner first")
    nets = [n["name"] for n in
            incus_json("network", "list", "--format", "json")]
    if net not in nets:
        sys.exit(f"smoke: network {net!r} missing; create it outside this "
                 "runner first")
    fx = Fixture()
    print(f"smoke fixture: base={fx.base} vm={fx.vm_name}")
    print(f"smoke fixture: HOME={fx.share_home} "
          f"XDG_STATE_HOME={fx.state} project={fx.project}")
    try:
        step_input_validation(fx)
        step_first_up(fx)
        step_mapping(fx)
        step_ssh(fx)
        step_toolchain(fx)
        step_podman(fx)
        step_idempotence(fx)
        step_guards(fx)
        step_destroy_recreate(fx)
    except Exception as exc:
        FAILURES.append(f"exception: {exc}")
        print(f"EXC  - {exc}")
        import traceback
        traceback.print_exc()
        fx.keep = True
    if FAILURES:
        print(f"\nsmoke FAILED ({len(FAILURES)} checks); preserving "
              f"VM {fx.vm_name!r} and fixture {fx.base}")
        return 1
    fx.keep = False
    fx.destroy()
    print(f"smoke owned instance destroyed; the pinned image alias "
          f"omp-base-<owner> is intentionally left in place")
    shutil.rmtree(fx.base, ignore_errors=True)
    print("\nsmoke PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
