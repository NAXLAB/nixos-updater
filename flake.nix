{
  description = "NixOS Updater: GTK4/libadwaita front end for flake update -> build -> switch";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in {
      packages = forAll (pkgs: rec {
        nixos-updater = pkgs.callPackage ./nix/package.nix { };
        default = nixos-updater;
      });

      apps = forAll (pkgs: {
        default = {
          type = "app";
          program = "${self.packages.${pkgs.stdenv.hostPlatform.system}.default}/bin/nixos-updater";
        };
      });

      # `nix develop`, then `python -m nixos_updater` runs straight from the source tree.
      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          nativeBuildInputs = [ pkgs.gobject-introspection ];
          buildInputs = [
            (pkgs.python3.withPackages (ps: [ ps.pygobject3 ]))
            pkgs.gtk4 pkgs.libadwaita pkgs.adwaita-icon-theme
          ];
          shellHook = ''
            export XDG_DATA_DIRS="$XDG_DATA_DIRS:${pkgs.gtk4}/share/gsettings-schemas/${pkgs.gtk4.name}:${pkgs.adwaita-icon-theme}/share"
          '';
        };
      });

      # `nix flake check` runs the unit tests (GTK-free) in the sandbox.
      checks = forAll (pkgs: {
        tests = pkgs.runCommand "nixos-updater-tests" { nativeBuildInputs = [ pkgs.python3 ]; } ''
          cp -r ${./.} src && chmod -R u+w src && cd src
          export HOME=$TMPDIR
          python3 -W ignore -m unittest discover tests
          touch $out
        '';

        # Boots a VM with the module: options reach managed.json, the polkit policy is found, and the file
        # pkexec would run as root is the repo's script itself (not a generated wrapper).
        module = pkgs.testers.runNixOSTest {
          name = "nixos-updater-module";
          nodes.machine = { ... }: {
            imports = [ self.nixosModules.default ];
            programs.nixos-updater = { enable = true; checkFrequency = "monthly"; autoBuild = true; };
          };
          testScript = ''
            machine.wait_for_unit("multi-user.target")
            machine.succeed("test -x /run/current-system/sw/bin/nixos-updater")
            machine.succeed("grep -q monthly /etc/nixos-updater/managed.json")
            policy = "/run/current-system/sw/share/polkit-1/actions/dev.local.NixosUpdater.policy"
            helper = machine.succeed(f"grep -o '/nix/store[^<]*nixos-updater-helper' {policy}").strip()
            machine.succeed(f"head -1 {helper} | grep -q 'python3 -I'")
            machine.succeed(f"{helper} bogus; test $? -eq 2")   # refuses bad input, even as root
          '';
        };
      });

      nixosModules.default = import ./nix/module.nix self;
    };
}
