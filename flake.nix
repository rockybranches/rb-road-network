{
  description = "rb-road-network: road-distance market area analysis on a Cloudflare Python Worker, with its command-line client and data tools";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs?ref=nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      self,
      nixpkgs,
      flake-utils,
    }:
    flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = import nixpkgs { inherit system; };

        # Python Workers with a compatibility date after 2026-09-08 run
        # Python 3.14, and pywrangler builds worker/.venv-workers with that
        # same version. The Worker's tests and the repo root project accept
        # it too.
        #
        # Wheels from PyPI (numpy, shapely, pyogrio) expect the C++ runtime
        # and zlib in the system's library directories. The wrapper puts them
        # on the library path of Python alone; set for the whole shell, they
        # would break host programs built for another libc.
        python = pkgs.python314.buildEnv.override {
          makeWrapperArgs = [
            "--prefix"
            "LD_LIBRARY_PATH"
            ":"
            (pkgs.lib.makeLibraryPath [
              pkgs.stdenv.cc.cc.lib
              pkgs.zlib
            ])
          ];
        };

        # Developing and deploying the Worker (worker/).
        workerTools = [
          python
          # Runs both Python projects. pywrangler also shells out to it.
          pkgs.uv
          # pywrangler reaches wrangler through `npx wrangler`.
          pkgs.nodejs
          # wrangler with a workerd that Nix has patched to run anywhere,
          # including NixOS and musl systems where the one npm downloads
          # cannot start. See npmPrefix below.
          pkgs.wrangler
        ];

        # npx runs a command found in npm's global bin directory instead of
        # downloading it. Pointing the prefix at the wrangler package makes
        # pywrangler's `npx wrangler` use the Nix one.
        npmPrefix = "${pkgs.wrangler}";

        # Keep uv on the Python above. One it downloads, or one from the host
        # system, may be built for another libc than the libraries in this
        # shell (GDAL, for one), and the two cannot be mixed.
        uvEnv = {
          UV_PYTHON = "${python}/bin/python3.14";
          UV_PYTHON_DOWNLOADS = "never";
        };

        # tools/ingest and scripts/: fetching and converting the source data.
        dataTools = [
          pkgs.gdal # ogr2ogr, gdal_rasterize
          pkgs.aria2
          pkgs.sqlite
          pkgs.unzip
          pkgs.wget
          pkgs.jq
        ];

        # The `rb` helper: one command for the day-to-day tasks.
        rb = pkgs.writeShellApplication {
          name = "rb";
          runtimeInputs = workerTools ++ [
            pkgs.gum
            pkgs.git
          ];
          runtimeEnv = uvEnv // {
            NPM_CONFIG_PREFIX = npmPrefix;
          };
          text = builtins.readFile ./scripts/devkit-shell.sh + builtins.readFile ./scripts/rb.sh;
        };

        rb-road-network = pkgs.python3Packages.callPackage ./default.nix { };
      in
      {
        packages = {
          inherit rb rb-road-network;
          default = rb-road-network;
        };

        apps.rb = {
          type = "app";
          program = "${rb}/bin/rb";
          meta.description = "Helper commands for developing and deploying rb-road-network";
        };

        devShells.default = pkgs.mkShell {
          packages =
            workerTools
            ++ dataTools
            ++ [
              rb
              pkgs.gum
              pkgs.git
            ];

          env = uvEnv // {
            NPM_CONFIG_PREFIX = npmPrefix;
          };

          shellHook = ''
            export RB_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
            export RB_SRC="''${RB_SRC:-$RB_ROOT}"
            export RB_PATH="''${RB_PATH:-$RB_ROOT}"
            export RB_DATA="''${RB_DATA:-$HOME/Documents/rb_data}"

            # Nix's Python sets this for its own builds. Left in place, it
            # breaks every other interpreter, including the ones uv installs
            # and any virtualenv made from them outside this shell.
            unset _PYTHON_SYSCONFIGDATA_NAME

            # Greet a person, not direnv or `nix develop -c`.
            if [[ $- == *i* ]]; then
              rb help
            fi
          '';
        };
      }
    );
}
