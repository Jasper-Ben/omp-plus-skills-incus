# omp+skills Incus development VM

A small lifecycle CLI (`./vm`) for running [OMP](https://omp.sh/) with
[mattpocock/skills](https://github.com/mattpocock/skills) inside an isolated
Debian 13 virtual machine managed by [Incus](https://linuxcontainers.org/incus/).

The host project directory is shared into the VM over virtiofs, allowing agents
to work on the project in a controlled environment while keeping dependencies
and execution isolated from the host system. Host files shared into the guest
appear with your host UID/GID through an explicit virtiofs UID/GID mapping
(guest `dev` UID/GID 1000 maps to your user).

## Requirements

Install the following on the host machine before starting the VM:

1. **Incus** client and server 7.0.2 or newer (`incus` package; on Debian 13
   it is available in `trixie-backports`)
2. **A working QEMU/KVM** virtualization backend
3. **Rust virtiofsd** with UID/GID translation support (`virtiofsd` package)
4. **Python 3.11+** for the `./vm` launcher

Your user must be a member of the `incus-admin` group (never run `./vm` with
`sudo`). The selected storage pool (`INCUS_STORAGE_POOL`, default `default`)
and network (`INCUS_NETWORK`, default `incusbr0`) must already exist; the
launcher never creates or modifies host Incus resources.

### Storage pool and network

`./vm` consumes Incus storage pools and networks but never creates or
modifies them; they are host resources you set up once.

The defaults (`default` pool, `incusbr0` network) are what a fresh daemon
gets when you run `incus admin init` (including `incus admin init --minimal`,
which creates a `dir` pool named `default` and a NAT bridge named `incusbr0`).
Check that they exist:

```sh
incus storage list
incus network list
```

If they are missing, create them explicitly:

```sh
incus storage create default dir
incus network create incusbr0 ipv4.address=auto ipv4.nat=true ipv6.address=none
```

To keep regression-test VMs away from your normal Incus resources, the smoke
suite (`tests/smoke_incus.py`) can use dedicated ones, also created once
outside the runner:

```sh
incus storage create omp-smoke-pool dir
incus network create omp-smoke-br ipv4.address=auto ipv4.nat=true ipv6.address=none
INCUS_STORAGE_POOL=omp-smoke-pool INCUS_NETWORK=omp-smoke-br \
  python3 tests/smoke_incus.py
```

Both the launcher and the smoke suite fail fast with a clear error if the
selected pool or network does not exist.

## Usage

### Start the VM

Set `PROJECTS_DIR` to the project directory you want to mount into the VM,
then start it:

```sh
PROJECTS_DIR=<HOST_PATH_TO_PROJECT> ./vm up
```

For example:

```sh
PROJECTS_DIR=$HOME/src/my-project ./vm up
```

`up` is idempotent: it creates the VM on first use, starts it when stopped,
provisions a fresh guest once, and refreshes SSH integration. Installed data
is preserved on every later run.

### Connect to the VM

SSH into the VM:

```sh
./vm ssh
```

Use X11 forwarding when browser-based login is required, for example when
authenticating with an LLM provider:

```sh
./vm ssh -Y
```

Run a single command in the VM (exit code is propagated):

```sh
./vm ssh -- ls
```

### Lifecycle commands

| Command | Purpose |
| --- | --- |
| `./vm up` | Create/start the VM, provision once, refresh SSH integration |
| `./vm ssh [-X\|-Y] [-- COMMAND ...]` | Interactive login or remote command |
| `./vm provision` | Re-run guest provisioning on a running VM |
| `./vm halt` | Gracefully stop the VM (60s timeout) |
| `./vm status` | Report Incus and provisioning state |
| `./vm destroy [--yes]` | Stop and delete the VM (keeps shares and base image) |

Configuration is taken from environment variables: `PROJECTS_DIR` (required
when creating), `VM_NAME` (default `omp`), `VM_MEM` (MiB, default `8192`),
`VM_CPUS` (default `4`), `VM_DISK` (GiB, root disk size, default `150`),
`INCUS_STORAGE_POOL` (default `default`), and `INCUS_NETWORK` (default
`incusbr0`).

### Locate your project inside the VM

The project directory is mounted at:

```sh
/home/dev/<BASENAME_OF_PROJECTS_DIR>
```

For example, if the host project path is:

```sh
/home/alice/src/my-project
```

then the project will be available inside the VM at:

```sh
/home/dev/my-project
```

## Making packages and tools available to omp

omp can use any tools available inside the VM. The recommended approach is to
define project-specific tooling with `direnv` and a Nix flake.

### Option 1: direnv and Nix flake recommended

Using `direnv` with a Nix flake makes project dependencies deterministic and
reproducible, even in a newly provisioned VM.

For example, in a Go project, add a `flake.nix` file:

```nix
{
  description = "Minimal Go project";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";

      pkgs = import nixpkgs {
        inherit system;
      };
    in
    {
      devShells.${system}.default = pkgs.mkShell {
        packages = with pkgs; [
          go
          gopls
          golangci-lint
        ];
      };
    };
}
```

Search for available Nix packages here:

<https://search.nixos.org/packages?channel=unstable>

Then add a `.envrc` file to the project root:

```sh
use flake
watch_file flake.nix flake.lock
```

Allow the environment:

```sh
direnv allow
```

The configured tools should now be available whenever you enter the project
directory.

Commit the following files to your project:

```text
flake.nix
flake.lock
.envrc
```

Add `.direnv` to `.gitignore`:

```gitignore
.direnv
```

### Option 2: apt-get

The `dev` user has passwordless `sudo` configured, so you can install
packages directly inside the VM:

```sh
sudo apt-get update
sudo apt-get install <package>
```

This is useful for quick experiments, but less reproducible than the Nix-based
approach.

## Running omp

After connecting to the VM and entering your mounted project directory, run:

```sh
omp
```

See [here](https://github.com/mattpocock/skills) on the usage of the preinstalled skills.

## Notes

- Use the Nix flake approach for project dependencies that should be reproducible.
- Use `apt-get` for ad-hoc tools or debugging inside the VM.
- Use `./vm ssh -X` only when X11 forwarding is required.

For `ssh -X`/`-Y` to work, the **host** shell that runs `./vm` must itself
have a working X11 setup: `$DISPLAY` set and `xauth` installed. OpenSSH only
requests forwarding when `$DISPLAY` is present in the client environment, so
a plain Wayland session without XWayland (`$DISPLAY` unset) silently forwards
nothing and X11 apps in the VM fail with `Missing X server or $DISPLAY`.
On Hyprland/wlroots, launch `./vm` from an XWayland terminal or export
`DISPLAY` first. Panes of an already-running tmux session pick up the
display of the most recent attach automatically.
- Your host `~/.omp` is shared into the VM at `/home/dev/.omp`, so OMP
  configuration and skills persist across VM recreation.
- Because only the development identity is mapped into the shares, running
  `sudo` in the VM against a shared file can be denied (`Input/output error`).
  This is intentional: guest root is deliberately unmapped. Use `./vm ssh`
  (the mapped `dev` identity) for work on shared files.
