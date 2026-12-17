# home-manager module: agent-account and its account homes.
#
# Writes ~/.config/agent-accounts/config.json, installs `agent-account`, and
# (routeClaude) a `claude` command that starts every session through it, so
# shells, resumes and other tools land on an account with usage left.
# Each extra account home links the shared parts of ~/.claude (or ~/.codex):
# conversations, settings and instructions are shared; the login is not.
self:
{ config, lib, pkgs, ... }:

let
  cfg = config.programs.agent-accounts;
  package = cfg.package;
  router = "${lib.getExe' package "agent-account"}";
  accountType = lib.types.submodule {
    options = {
      name = lib.mkOption {
        type = lib.types.strMatching "[a-z0-9][a-z0-9-]{0,31}";
        description = "Account name, e.g. claude-2.";
      };
      provider = lib.mkOption { type = lib.types.enum [ "claude" "codex" ]; };
      home = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "CLAUDE_CONFIG_DIR / CODEX_HOME for this login, relative to $HOME (null: the default login).";
      };
    };
  };
  extra = builtins.filter (a: a.home != null) cfg.accounts;
  defaultHome = { claude = ".claude"; codex = ".codex"; };
  shared = { claude = cfg.sharedClaudeEntries; codex = cfg.sharedCodexEntries; };
in
{
  options.programs.agent-accounts = {
    enable = lib.mkEnableOption "agent-account routing across Claude and Codex logins";
    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      defaultText = lib.literalExpression "agent-dispatch.packages.\${system}.default";
    };
    minPercent = lib.mkOption {
      type = lib.types.ints.between 0 100;
      default = 5;
      description = "Least percent left for an account to be chosen.";
    };
    accounts = lib.mkOption {
      type = lib.types.listOf accountType;
      default = [
        { name = "claude-1"; provider = "claude"; }
        { name = "codex-1"; provider = "codex"; }
      ];
      description = "Accounts in preference order.";
    };
    routeClaude = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Install a `claude` command that runs every session through agent-account.";
    };
    claudeCommand = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Absolute path of the real Claude Code executable (required with routeClaude).";
    };
    codexCommand = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Executable agent-account runs for Codex (null: codex on PATH).";
    };
    sharedClaudeEntries = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "projects" "file-history" "history.jsonl" "plans" "todos" "session-env"
        "shell-snapshots" "paste-cache" "uploads" "plugins" "skills" "hooks" "agents"
        "commands" "settings.json" "settings.local.json" "CLAUDE.md" "statusline.sh"
        "shell-init.sh"
      ];
      description = "Entries of ~/.claude every extra Claude home links (conversations, settings).";
    };
    sharedCodexEntries = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "sessions" "archived_sessions" "history.jsonl" "AGENTS.md" "config.toml" "hooks"
        "hooks.json" "rules" "skills" "prompts"
      ];
      description = "Entries of ~/.codex every extra Codex home links.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = !cfg.routeClaude || (cfg.claudeCommand != null && lib.hasPrefix "/" cfg.claudeCommand);
        message = "programs.agent-accounts.routeClaude needs an absolute claudeCommand (the real executable).";
      }
      {
        assertion = lib.allUnique (map (a: a.name) cfg.accounts);
        message = "programs.agent-accounts account names must be unique.";
      }
    ];

    home.packages = [
      (pkgs.writeShellScriptBin "agent-account" ''exec ${router} "$@"'')
    ] ++ lib.optional cfg.routeClaude (
      lib.hiPrio (pkgs.writeShellScriptBin "claude" ''exec ${router} run claude "$@"'')
    );

    xdg.configFile."agent-accounts/config.json".text = builtins.toJSON {
      min_percent = cfg.minPercent;
      commands = lib.filterAttrs (_: v: v != null) {
        claude = cfg.claudeCommand;
        codex = cfg.codexCommand;
      };
      accounts = map (a: {
        inherit (a) name provider;
        home = if a.home == null then null else "~/${a.home}";
      }) cfg.accounts;
    };

    # Links only what exists in the default home and is not already in the
    # account home, so an account's own files are never replaced.
    home.activation.agentAccountHomes = lib.hm.dag.entryAfter [ "linkGeneration" ] (
      lib.concatMapStrings (a: ''
        mkdir -p "$HOME/${a.home}" && chmod 700 "$HOME/${a.home}"
        for entry in ${lib.escapeShellArgs shared.${a.provider}}; do
          if [ -e "$HOME/${defaultHome.${a.provider}}/$entry" ] && [ ! -e "$HOME/${a.home}/$entry" ] && [ ! -L "$HOME/${a.home}/$entry" ]; then
            ln -s "$HOME/${defaultHome.${a.provider}}/$entry" "$HOME/${a.home}/$entry"
          fi
        done
      '') extra
    );
  };
}
