# The rb-road-network command-line client. It only talks to the Worker over
# HTTP; the Worker itself is deployed to Cloudflare, not built by Nix.
#
# Called from flake.nix with python3Packages.callPackage.
{
  lib,
  buildPythonApplication,
  hatchling,
  click,
  geopandas,
  pytestCheckHook,
}:

buildPythonApplication {
  pname = "rb-road-network";
  version = (lib.importTOML ./pyproject.toml).project.version;
  pyproject = true;

  # Only what the wheel and its tests need, so that changes elsewhere in the
  # repository do not rebuild it.
  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.unions [
      ./pyproject.toml
      ./README.md
      ./rb_road_network
      ./tests
    ];
  };

  build-system = [ hatchling ];

  dependencies = [
    click
    geopandas
  ];

  nativeCheckInputs = [ pytestCheckHook ];

  meta = {
    homepage = "https://github.com/rockybranches/rb-road-network";
    description = "Command-line client for road-distance market area analysis and demographic reporting";
    mainProgram = "rb-road-network";
  };
}
