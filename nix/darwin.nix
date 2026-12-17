# nix-darwin module: Agent Dispatch as a kept-alive launchd USER agent
# (`agent-dispatch watch`) holding an outbound long poll on a Soma hub
# subscription over tasks.dispatch. Each Requested task becomes an agent session
# in a new tab of the user's Herdr server. Nothing reaches into this machine.
#
# Options are generic; a consumer's config supplies the hub URL, its
# subscription and how to read the job's own credential.
#
# Runs in the login session (gui/<uid>) so credentialCommand can read the login
# Keychain (ssh-descended shells cannot) and herdr reaches the user's server.
self:
{ config, lib, pkgs, ... }:

let
  cfg = config.services.agent-dispatch;
  exe = lib.getExe' cfg.package "agent-dispatch";
  optional = name: value: lib.optionalAttrs (value != null) { ${name} = value; };

  triggerFile = pkgs.writeText "agent-dispatch-triggers.json" (builtins.toJSON (
    lib.mapAttrs (_: rule: {
      inherit (rule) source;
      task_template = rule.taskTemplate;
    }) cfg.triggers
  ));

  environment = {
    HOME = "/Users/${cfg.user}";
    PATH = cfg.path;
    AGENT_DISPATCH_HUB_URL = cfg.hubUrl;
    AGENT_DISPATCH_SUBSCRIPTION_ID = cfg.subscriptionId;
    AGENT_DISPATCH_STATE_DIR = cfg.stateDir;
    AGENT_DISPATCH_HERDR_SESSION = cfg.herdrSession;
    AGENT_DISPATCH_RUNTIME = cfg.runtime;
    AGENT_DISPATCH_CORE = cfg.core;
    AGENT_DISPATCH_CWD = cfg.cwd;
    AGENT_DISPATCH_PROMPT_FILE = cfg.promptFile;
    AGENT_DISPATCH_DUE_TASKS_ENABLED = lib.boolToString cfg.dueTasks.enable;
    AGENT_DISPATCH_LOCATION_STREAM = cfg.dueTasks.locationStream;
    AGENT_DISPATCH_DAY_START_MINUTES = toString cfg.dayStartMinutes;
  }
  // lib.optionalAttrs (cfg.credentialCommand != [ ]) {
    AGENT_DISPATCH_TOKEN_COMMAND = builtins.toJSON cfg.credentialCommand;
  }
  // lib.optionalAttrs (cfg.failureNotificationCommand != [ ]) {
    AGENT_DISPATCH_FAILURE_NOTIFICATION_COMMAND = builtins.toJSON cfg.failureNotificationCommand;
  }
  // lib.optionalAttrs (cfg.healthcheckUrlCommand != [ ]) {
    AGENT_DISPATCH_HEALTHCHECK_URL_COMMAND = builtins.toJSON cfg.healthcheckUrlCommand;
  }
  // lib.optionalAttrs (cfg.triggers != { }) { AGENT_DISPATCH_TRIGGER_FILE = toString triggerFile; }
  // optional "AGENT_DISPATCH_DUE_TASKS_SINCE" cfg.dueTasks.since
  // optional "AGENT_DISPATCH_TIME_ZONE" cfg.timeZone
  // optional "AGENT_DISPATCH_HERDR_WORKSPACE" cfg.herdrWorkspace
  // lib.optionalAttrs (cfg.runtime == "rex") {
    AGENT_DISPATCH_REX_SOCKET = cfg.rex.socket;
    AGENT_DISPATCH_REX_CODEX_SOCKET = cfg.rex.codexSocket;
    AGENT_DISPATCH_REX_SESSION = cfg.rex.session;
    AGENT_DISPATCH_REX_CREATE_SESSION = if cfg.rex.createSession then "true" else "false";
  }
  // optional "AGENT_DISPATCH_DEFAULT_AGENT" cfg.defaultAgent
  // optional "AGENT_DISPATCH_FALLBACK_AGENT" cfg.fallbackAgent
  // lib.optionalAttrs (cfg.agents != null) {
    AGENT_DISPATCH_AGENTS = builtins.toJSON (
      lib.mapAttrs (_: a: lib.filterAttrs (_: v: v != null) a) cfg.agents
    );
  }
  // lib.optionalAttrs (cfg.minQuotaPercent != null) {
    AGENT_DISPATCH_MIN_QUOTA_PERCENT = toString cfg.minQuotaPercent;
  };

  # The CLI with this machine's settings, so `agent-dispatch prompt` and `once`
  # in a shell see the same configuration as the daemon.
  wrapper = pkgs.writeShellScriptBin "agent-dispatch" ''
    ${lib.concatStrings (lib.mapAttrsToList (k: v: "export ${k}=${lib.escapeShellArg v}\n") (removeAttrs environment [ "HOME" "PATH" ]))}
    exec ${exe} "$@"
  '';

  agentType = lib.types.submodule {
    options = {
      kind = lib.mkOption {
        type = lib.types.enum [ "claude" "codex" ];
        description = "Herdr agent kind.";
      };
      model = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Model id passed as --model (null: the agent's own default).";
      };
      effort = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Reasoning effort (claude --effort, codex model_reasoning_effort).";
      };
    };
  };
in
{
  options.services.agent-dispatch = {
    enable = lib.mkEnableOption "opening an agent session in Herdr for each Soma task marked dispatch Requested";

    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      description = "The installed job package.";
    };

    user = lib.mkOption {
      type = lib.types.str;
      description = "Login user whose session runs the agent, its Herdr server and the agents.";
      example = "local-user";
    };

    hubUrl = lib.mkOption {
      type = lib.types.str;
      description = "HTTPS origin of the Soma hub.";
      example = "https://soma.example.workers.dev";
    };

    subscriptionId = lib.mkOption {
      type = lib.types.str;
      description = "Hub subscription on tasks.dispatch that this job consumes.";
    };

    credentialCommand = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = ''
        argv printing this job's own hub token, run in the agent's login session
        (e.g. a login-Keychain lookup). Never put the token itself in Nix.
      '';
      example = [ "/usr/bin/security" "find-generic-password" "-s" "agent-dispatch" "-a" "hub" "-w" ];
    };

    failureNotificationCommand = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Optional notification command reading a task reference from stdin after a confirmed dispatch failure.";
    };

    healthcheckUrlCommand = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Optional command printing this service's Healthchecks-compatible base ping URL.";
    };

    runtime = lib.mkOption {
      type = lib.types.enum [ "tui" "core" "rex" ];
      default = "tui";
      description = "Dispatcher runtime: legacy Herdr TUI, native Herdr core, or Rex.";
    };

    rex = {
      socket = lib.mkOption {
        type = lib.types.str;
        default = "/Users/${cfg.user}/Library/Application Support/rex/server.sock";
        description = "Local Rex Unix socket.";
      };

      codexSocket = lib.mkOption {
        type = lib.types.str;
        default = "${cfg.stateDir}/codex.sock";
        description = "Owner-only Unix socket for the dedicated Codex app-server.";
      };

      session = lib.mkOption {
        type = lib.types.str;
        default = "Default";
        description = "Full Rex session ID or an unambiguous session label.";
      };

      createSession = lib.mkEnableOption "creating the named Rex session on its first eligible dispatch";
    };

    core = lib.mkOption {
      type = lib.types.str;
      default = "herdr-core";
      description = "Native core executable on the service PATH.";
    };

    herdrSession = lib.mkOption {
      type = lib.types.str;
      default = "default";
      description = "Herdr server session that receives the agent tabs.";
    };

    herdrWorkspace = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "TUI workspace id, or required native herdr.space id when runtime is core.";
      example = "w1";
    };

    cwd = lib.mkOption {
      type = lib.types.str;
      default = "/Users/${cfg.user}";
      defaultText = lib.literalExpression ''"/Users/''${user}"'';
      description = "Directory each agent session starts in.";
    };

    dueTasks = {
      enable = lib.mkEnableOption "automatic AI due-task dispatch at 05:00 in the last known location timezone";
      since = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Earliest due date (YYYY-MM-DD) admitted to automatic dispatch. Required to enable; older backlog stays untouched.";
      };
      locationStream = lib.mkOption {
        type = lib.types.str;
        default = "location";
        description = "Soma stream carrying live OwnTracks location fixes; needs this consumer's exact streams:read grant.";
      };
    };

    triggers = lib.mkOption {
      default = { };
      description = "Persistent rules which create requested tasks. Each named rule runs independently.";
      type = lib.types.attrsOf (lib.types.submodule {
        options = {
          enable = lib.mkOption {
            type = lib.types.bool;
            default = true;
            description = "Run the rule in launchd. A disabled rule is still available for CLI inspection.";
          };
          intervalSeconds = lib.mkOption {
            type = lib.types.ints.positive;
            default = 60;
            description = "launchd interval for examining the trigger source.";
          };
          taskTemplate = lib.mkOption {
            type = lib.types.nonEmptyStr;
            description = "ID of a live Soma task holding the title, instructions and task metadata to copy.";
          };
          source = lib.mkOption {
            type = lib.types.attrsOf lib.types.anything;
            description = "Agent Dispatch source definition. See the CLI and README for disk, schedule and command formats. Do not put secrets here.";
          };
        };
      });
    };

    timeZone = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Task calendar IANA timezone (null: host local zone).";
    };

    dayStartMinutes = lib.mkOption {
      type = lib.types.ints.between 0 1439;
      default = 0;
      description = "Task logical day starts this many minutes after midnight.";
    };

    promptFile = lib.mkOption {
      type = lib.types.str;
      default = "/Users/${cfg.user}/.config/agent-dispatch/prompt.md";
      defaultText = lib.literalExpression ''"/Users/''${user}/.config/agent-dispatch/prompt.md"'';
      description = ''
        The prompt template ({task_id} and {title} are filled in). User state:
        absent means the built-in default; `agent-dispatch prompt > <file>` starts
        a copy to edit.
      '';
    };

    agents = lib.mkOption {
      type = lib.types.nullOr (lib.types.attrsOf agentType);
      default = null;
      description = ''
        Alias table: an alias named in a task title (whole words, longest first)
        picks that agent. Replaces the built-in table (opus, sonnet, fable 5.1,
        codex); null keeps it.
      '';
      example = lib.literalExpression ''{ opus = { kind = "claude"; model = "claude-opus-5-5"; }; codex = { kind = "codex"; effort = "medium"; }; }'';
    };

    defaultAgent = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Alias used while its provider has quota left (null: opus).";
    };

    fallbackAgent = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Alias used when the default's provider has none (null: codex).";
    };

    minQuotaPercent = lib.mkOption {
      type = lib.types.nullOr lib.types.number;
      default = null;
      description = "Least effective quota percent (quota-axi) that counts as available (null: 1).";
    };

    path = lib.mkOption {
      type = lib.types.str;
      default = "/etc/profiles/per-user/${cfg.user}/bin:/run/current-system/sw/bin:/usr/bin:/bin";
      defaultText = lib.literalExpression ''"/etc/profiles/per-user/''${user}/bin:/run/current-system/sw/bin:/usr/bin:/bin"'';
      description = "PATH for the daemon; must contain herdr and quota-axi (and the agents quota-axi probes).";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/Users/${cfg.user}/.local/state/agent-dispatch";
      defaultText = lib.literalExpression ''"/Users/''${user}/.local/state/agent-dispatch"'';
      description = "State and the log (XDG state dir).";
    };

    label = lib.mkOption {
      type = lib.types.str;
      default = "com.alexmiller.agent-dispatch";
      description = "launchd Label (immutable once shipped).";
    };
  };

  config = lib.mkIf cfg.enable (lib.mkMerge [ {
    assertions = [ {
      assertion = !cfg.dueTasks.enable || cfg.dueTasks.since != null;
      message = "Agent Dispatch automatic due tasks require dueTasks.since before activation.";
    } ] ++ lib.mapAttrsToList (name: rule: {
      assertion = builtins.match "[A-Za-z0-9][A-Za-z0-9_-]{0,63}" name != null
        && builtins.elem (rule.source.type or null) [ "disk" "schedule" "command" ];
      message = "Agent Dispatch trigger ${name} requires a valid name and a disk, schedule, or command source.";
    }) cfg.triggers;

    # agent-account (on the daemon PATH) starts each Claude worker on a login
    # with usage left; accounts come from ~/.config/agent-accounts/config.json.
    environment.systemPackages = [
      wrapper
      (pkgs.writeShellScriptBin "agent-account" ''exec ${lib.getExe' cfg.package "agent-account"} "$@"'')
    ];

    system.activationScripts.postActivation.text = lib.mkAfter ''
      # launchd opens StandardOutPath before the job runs; create it as the
      # user so no parent (~/.local/state) ends up owned by root.
      /usr/bin/sudo -u ${lib.escapeShellArg cfg.user} /bin/mkdir -p ${lib.escapeShellArg cfg.stateDir}
    '';

    launchd.user.agents.agent-dispatch-codex.serviceConfig = lib.mkIf (cfg.runtime == "rex") {
      Label = "${cfg.label}.codex";
      ProgramArguments = [
        (toString (pkgs.writeShellScript "agent-dispatch-codex" ''
          set -eu
          umask 077
          mkdir -p ${lib.escapeShellArg (builtins.dirOf cfg.rex.codexSocket)}
          exec codex app-server --listen ${lib.escapeShellArg "unix://${cfg.rex.codexSocket}"}
        ''))
      ];
      EnvironmentVariables = {
        inherit (environment) HOME PATH;
      };
      RunAtLoad = true;
      KeepAlive = true;
      ThrottleInterval = 10;
      StandardErrorPath = "${cfg.stateDir}/codex-app-server.log";
    };

    launchd.user.agents.agent-dispatch.serviceConfig = {
      Label = cfg.label;
      ProgramArguments = [ exe "watch" ];
      EnvironmentVariables = environment;
      RunAtLoad = true;
      KeepAlive = true;
      # A crashing job restarts at most every 30 s; the job itself never spins.
      ThrottleInterval = 30;
      ProcessType = "Background";
      WorkingDirectory = cfg.stateDir;
      StandardOutPath = "${cfg.stateDir}/agent-dispatch.log";
      StandardErrorPath = "${cfg.stateDir}/agent-dispatch.log";
    };
  } {
    launchd.user.agents = lib.mapAttrs' (name: rule:
      lib.nameValuePair "agent-dispatch-trigger-${name}" {
        serviceConfig = {
          Label = "${cfg.label}.trigger.${name}";
          ProgramArguments = [ exe "trigger" "run" name ];
          EnvironmentVariables = environment;
          RunAtLoad = true;
          StartInterval = rule.intervalSeconds;
          ProcessType = "Background";
          WorkingDirectory = cfg.stateDir;
          StandardErrorPath = "${cfg.stateDir}/agent-dispatch.log";
        };
      }
    ) (lib.filterAttrs (_: rule: rule.enable) cfg.triggers);
  } ]);
}
