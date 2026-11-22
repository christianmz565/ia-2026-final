{
  description = "A flake";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs?ref=nixos-26.05";
    nixpkgs-unstable.url = "github:nixos/nixpkgs?ref=nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      nixpkgs,
      nixpkgs-unstable,
      flake-utils,
      ...
    }:
    flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = import nixpkgs {
          inherit system;
          config.allowUnfree = true;
        };
        unstable = import nixpkgs-unstable {
          inherit system;
          config.allowUnfree = true;
        };

        xits-font = pkgs.stdenv.mkDerivation {
          pname = "xits-font";
          version = pkgs.texlivePackages.xits.version;

          src = pkgs.texlivePackages.xits;
          dontUnpack = true;
          dontBuild = true;

          installPhase = ''
            runHook preInstall
            mkdir -p $out/share/fonts/opentype
            find $src -name "*.otf" -exec cp {} $out/share/fonts/opentype/ \;
            runHook postInstall
          '';
        };

        fonts =
          with pkgs;
          [
            stix-two
            xits-math
            cm_unicode
            lato
          ]
          ++ [ xits-font ];

        ldLibraries = with pkgs; [
          stdenv.cc.cc.lib
          zlib
          zstd
          openssl
          glib
          libglvnd
          libx11
        ];
      in
      {
        devShells.default = pkgs.mkShell {
          packages = pkgs.lib.flatten [
            (with pkgs; [
              uv
              just
              (texlive.withPackages (
                ps: with ps; [
                  scheme-medium
                  latexmk
                  orcidlink
                  booktabs
                  microtype
                  xurl
                  placeins
                  soul
                  ulem
                  changes
                  latexdiff
                  sttools
                  threeparttable
                  appendix
                  breakurl
                  wrapfig
                  multirow
                  ncctools
                ]
              ))
            ])
            fonts
            (with unstable; [
              typst
              tinymist
              typstyle
            ])
          ];

          buildInputs = [ pkgs.bashInteractive ];

          shellHook = ''
            unset SOURCE_DATE_EPOCH
          '';

          env = {
            TYPST_FONT_PATHS = pkgs.lib.concatMapStringsSep ":" (f: "${f}/share/fonts") fonts;
            UV_PYTHON_PREFERENCE = "only-managed";
            NIX_LD = "${pkgs.stdenv.cc.bintools.dynamicLinker}";
            NIX_LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath ldLibraries;
          };
        };
      }
    );
}
