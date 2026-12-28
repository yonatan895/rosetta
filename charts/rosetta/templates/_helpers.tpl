{{/*
Shared helpers; no general-purpose PodSpec framework. Protected defaults
(selectors, ports, probes, keys) stay in the resource templates, not values.
*/}}
{{- define "rosetta.image" -}}
{{- $tagHint := ternary " (full git SHA)" "" (has .name (list "agent" "ingest")) -}}
{{ required (printf "images.%s.repository is required" .name) .image.repository }}{{ with .image.digest }}@{{ . }}{{ else }}:{{ required (printf "images.%s.tag is required%s" $.name $tagHint) $.image.tag }}{{ end }}
{{- end -}}

{{/* Site tunables (scripts/airgap/tunables.py): the pod's set keys as env entries in name
     order, nothing while none is set. The mapper writes tunables.<pod>.<KEY>; the schema
     refuses an unknown key, a key under a pod that does not read it and a value outside
     its range. A whole number goes through int64 (a values-file number is a float64,
     which toString would print in exponent form from 1e6 up). */}}
{{- define "rosetta.tunablesEnv" -}}
{{- range $name, $value := (dig .pod (dict) (.ctx.Values.tunables | default (dict))) }}
- name: {{ $name }}
  value: {{ include "rosetta.tunableValue" $value }}
{{- end }}
{{- end -}}

{{/* The changed limits of limits.yaml that a pod reads (src/rosetta/limits.py), written the same way
     from limits.<pod>.<VARIABLE>. A limit is in the env of each pod that reads it and of no other,
     so changing one restarts exactly those. */}}
{{- define "rosetta.limitsEnv" -}}
{{- range $name, $value := (dig .pod (dict) (.ctx.Values.limits | default (dict))) }}
- name: {{ $name }}
  value: {{ include "rosetta.tunableValue" $value }}
{{- end }}
{{- end -}}

{{- /* The progressDeadlineSeconds of a Deployment, or nothing: the chart's own (`own`, 0 where the
     Kubernetes default of 600 holds), and with deploy.rollout_wait_s of limits.yaml at least ten times
     that wait. kubectl ends a wait as soon as this time is over, and the deploy waits for one
     workload after the other, so the last one may have stood still through all the waits before. */ -}}
{{- define "rosetta.progressDeadline" -}}
{{- $wait := mul 10 (int64 (dig "deployments" "ROLLOUT_WAIT_S" 0 (.ctx.Values.limits | default dict))) -}}
{{- if or .own (gt $wait 600) -}}
{{- max $wait .own -}}
{{- end -}}
{{- end -}}

{{- /* A tunable's value as env text (a whole float64 without its ".0"). */ -}}
{{- define "rosetta.tunableValue" -}}
{{- if and (kindIs "float64" .) (eq (floor .) .) }}{{ int64 . | toString | quote }}{{ else }}{{ . | toString | quote }}{{ end -}}
{{- end -}}

{{- /* Seconds the longest turn may take: the larger of requestDeadlineSeconds and a tool-research
     turn's own deadline; with the request deadline off, route.timeoutSeconds, after which nobody is
     connected. */ -}}
{{- define "rosetta.longestTurnSeconds" -}}
{{- $turn := float64 (.Values.requestDeadlineSeconds | default 0) -}}
{{- if le $turn 0.0 -}}
{{- $turn = float64 .Values.route.timeoutSeconds -}}
{{- end -}}
{{- int64 (ceil (maxf $turn (float64 (dig "agent" "TOOL_RESEARCH_DEADLINE_S" 0 (.Values.tunables | default dict))))) -}}
{{- end -}}

{{- /* Seconds a stopped agent pod may take to end (docs/deploy.md#agent-shutdown): its longest turn,
     and 30 for the pause before SIGTERM and for closing. */ -}}
{{- define "rosetta.agentGraceSeconds" -}}
{{- add 30 (int64 (include "rosetta.longestTurnSeconds" .)) -}}
{{- end -}}

{{- define "rosetta.qdrantUrl" -}}
http://{{ required "qdrantRelease is required" .Values.qdrantRelease }}:6333
{{- end -}}

{{- define "rosetta.qdrantSecretName" -}}
{{ required "qdrantRelease is required" .Values.qdrantRelease }}-apikey
{{- end -}}

{{- define "rosetta.otelEndpoint" -}}
{{- if .Values.tracing.enabled -}}
{{- if .Values.tracing.endpoint -}}
{{ .Values.tracing.endpoint }}
{{- else -}}
http://openobserve:5080/api/default
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Switch helpers return "true" or nothing: a "false" string would be truthy. */}}
{{- define "rosetta.openobserveEnabled" -}}
{{- if and .Values.tracing.enabled (not .Values.tracing.endpoint) -}}true{{- end -}}
{{- end -}}

{{- define "rosetta.openobserveSecretName" -}}
{{ required "openobserve.credentialsSecretName is required (Secret with root-user-email, root-user-password, otlp-headers, metrics-auth)" .Values.openobserve.credentialsSecretName }}
{{- end -}}

{{- define "rosetta.otelcolEnabled" -}}
{{- $prereq := and .Values.metrics.enabled (include "rosetta.openobserveEnabled" .) -}}
{{- $enabled := $prereq -}}
{{- if kindIs "bool" .Values.metrics.collector.enabled -}}
{{- $enabled = .Values.metrics.collector.enabled -}}
{{- end -}}
{{- if and $enabled (not $prereq) -}}
{{- fail "metrics.collector.enabled=true requires metrics.enabled=true and the bundled OpenObserve (tracing.enabled=true, empty tracing.endpoint)" -}}
{{- end -}}
{{- if $enabled -}}true{{- end -}}
{{- end -}}

{{/* The collector reads the purge counts of the feedback service only where both are deployed. */}}
{{- define "rosetta.feedbackCollected" -}}
{{- if and (include "rosetta.otelcolEnabled" .) (include "rosetta.feedbackEnabled" .) -}}true{{- end -}}
{{- end -}}

{{/* One more scrape job of the configuration below, in its indentation. A helper of its own: the pod
annotation hashes that text, so scripts/ci/chart_options.py may put no mark inside it. */}}
{{- define "rosetta.otelcolFeedbackJob" }}
        - job_name: rag-feedback
          scrape_interval: 60s
          metrics_path: /metrics
          authorization:
            type: Bearer
            credentials_file: /etc/rag-feedback/service-token
          static_configs:
            - targets: ["rag-feedback:8080"]
{{- end -}}

{{/* The collector's configuration; its pod carries the checksum, since the collector reads it only at start.
Every agent pod is a target of its own: one DNS answer of Service rag-agent-pods holds them all, so the
collector needs no right on the Kubernetes API. The feedback service's token is named here as a file
only: the collector reads that file at every scrape, so a new token needs no restart of it. */}}
{{- define "rosetta.otelcolConfig" -}}
receivers:
  prometheus:
    config:
      scrape_configs:
        - job_name: rag-agent
          scrape_interval: 15s
          metrics_path: /metrics
          dns_sd_configs:
            - names: [rag-agent-pods]
              type: A
              port: 8080
              refresh_interval: 15s
        {{- if include "rosetta.feedbackCollected" . }}{{ include "rosetta.otelcolFeedbackJob" . }}{{ end }}
exporters:
  otlp_http:
    endpoint: http://openobserve:5080/api/default
    headers:
      Authorization: "${env:O2_AUTH}"
service:
  telemetry:
    metrics:
      level: none
  pipelines:
    metrics:
      receivers: [prometheus]
      exporters: [otlp_http]
{{- end -}}

{{- define "rosetta.serviceMonitorEnabled" -}}
{{- $enabled := .Values.metrics.enabled -}}
{{- if kindIs "bool" .Values.metrics.serviceMonitor.enabled -}}
{{- $enabled = .Values.metrics.serviceMonitor.enabled -}}
{{- end -}}
{{- if and $enabled (not .Values.metrics.enabled) -}}
{{- fail "metrics.serviceMonitor.enabled=true requires metrics.enabled=true: refusing to monitor a disabled exposition endpoint" -}}
{{- end -}}
{{- if $enabled -}}true{{- end -}}
{{- end -}}

{{/*
Off while z/OS reads are on (ADR-0012 D3(c)): the agent port also serves
/v1/chat and /v1/answer, which plan reads. In-namespace /metrics stays. Off too while
tool research lists a Splunk or a GitLab tool, whose caller paths are closed the
same way (ADR-0017 D4).
*/}}
{{- define "rosetta.agentPlatformScrape" -}}
{{- if and .Values.metrics.enabled (not (include "rosetta.zosReadEnabled" .)) (not (include "rosetta.toolResearchSplunk" .)) (not (include "rosetta.toolResearchGitlab" .)) -}}true{{- end -}}
{{- end -}}

{{- define "rosetta.feedbackEnabled" -}}
{{- if .Values.feedback.enabled -}}
{{- if not .Values.networkPolicy.enabled -}}
{{- fail "feedback.enabled=true requires networkPolicy.enabled=true: the feedback store's agent-only ingress limit is the NetworkPolicy; refusing to expose it on a bearer token alone" -}}
{{- end -}}
{{- if not .Values.feedback.secretName -}}
{{- fail "feedback.secretName is required when feedback.enabled=true" -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/*
What Open WebUI's users are told while the feedback store is on (ADR-0005): a JSON list of one
banner, else an empty one. The days are the store's own: its general window, and at most 90 for live
and failed turns (LIVE_AND_FAILED_DAYS in feedback/store.py), which it names as kept only while they
are, and the earlier messages of a chat, while those are kept for a replay. The browser remembers a
dismissal by id, so another window or either switch shows it again.
*/}}
{{- define "rosetta.conversationNotice" -}}
{{- $banners := list -}}
{{- if .Values.feedback.enabled -}}
{{- $days := int .Values.feedback.retentionDays -}}
{{- $span := ternary "1 day" (printf "%d days" $days) (eq $days 1) -}}
{{- $id := printf "rosetta-conversations-kept-%d" $days -}}
{{- $kept := printf ", for %s. This does not include answers that used z/OS, Splunk or GitLab, or questions that got an error." $span -}}
{{- if eq (toString (dig "agent" "FEEDBACK_LIVE_AND_FAILED_ENABLED" false (.Values.tunables | default dict))) "true" -}}
{{- $own := min 90 $days -}}
{{- $id = printf "%s-%d" $id $own -}}
{{- $kept = printf ", for %s. This includes answers that used z/OS, Splunk or GitLab, and questions that got an error." $span -}}
{{- if gt $days $own -}}
{{- $kept = printf ": for %s, or %d days when z/OS, Splunk or GitLab was used or an error came instead of an answer." $span $own -}}
{{- end -}}
{{- end -}}
{{- if eq (toString (dig "agent" "FEEDBACK_REPLAY_ENABLED" false (.Values.tunables | default dict))) "true" -}}
{{- $id = printf "%s-chat" $id -}}
{{- $kept = printf "%s The earlier messages of a chat are saved again with each new question in it." $kept -}}
{{- end -}}
{{- $banners = list (dict "id" $id "type" "info" "content" (printf "Your questions, the answers and your ratings are saved and read by the project team to improve the assistant%s Temporary chats are not saved. Do not paste passwords." $kept) "dismissible" true "timestamp" 1798000000) -}}
{{- end -}}
{{- $banners | toJson -}}
{{- end -}}

{{/*
An explicit boolean openwebui.ratings.enabled wins (Helm's `default` would
read false as unset), else feedback.enabled.
*/}}
{{- define "rosetta.openwebuiRatings" -}}
{{- $r := .Values.openwebui.ratings | default dict -}}
{{- if kindIs "bool" $r.enabled -}}
{{- if $r.enabled }}true{{ end -}}
{{- else if (.Values.feedback | default dict).enabled -}}
true
{{- end -}}
{{- end -}}

{{- define "rosetta.openwebuiEnabled" -}}
{{- if .Values.openwebui.enabled -}}
{{- $o := .Values.openwebui -}}
{{- if and ($o.ratings | default dict).enabled (not .Values.feedback.enabled) -}}
{{- fail "openwebui.ratings.enabled=true requires feedback.enabled=true: Open WebUI ratings are stored only by the agent's feedback store (ADR-0005)" -}}
{{- end -}}
{{- $oidc := $o.oidc | default dict -}}
{{- $egress := $o.idpEgress | default dict -}}
{{- $missing := list -}}
{{- if not $o.secretName }}{{ $missing = append $missing "openwebui.secretName" }}{{ end -}}
{{- if not $o.host }}{{ $missing = append $missing "openwebui.host" }}{{ end -}}
{{- if not $oidc.providerUrl }}{{ $missing = append $missing "openwebui.oidc.providerUrl" }}{{ end -}}
{{- if not $oidc.clientId }}{{ $missing = append $missing "openwebui.oidc.clientId" }}{{ end -}}
{{- if not $oidc.allowedRoles }}{{ $missing = append $missing "openwebui.oidc.allowedRoles" }}{{ end -}}
{{- if not $oidc.adminRoles }}{{ $missing = append $missing "openwebui.oidc.adminRoles" }}{{ end -}}
{{- if not $egress.cidrs }}{{ $missing = append $missing "openwebui.idpEgress.cidrs" }}{{ end -}}
{{- if not (.Values.route.destinationCA | default "" | trim) }}{{ $missing = append $missing "route.destinationCA" }}{{ end -}}
{{- if $missing -}}
{{- fail (printf "Open WebUI is enabled by default (ADR-0008) but required site inputs are missing: %s. Set them, or opt out with --set openwebui.enabled=false (OPENWEBUI_ENABLED=false in airgap.env)." (join ", " $missing)) -}}
{{- end -}}
{{- $shape := list -}}
{{- if not $oidc.groupClaim }}{{ $shape = append $shape "openwebui.oidc.groupClaim" }}{{ end -}}
{{- if not $oidc.rolesClaim }}{{ $shape = append $shape "openwebui.oidc.rolesClaim" }}{{ end -}}
{{- if not ($oidc.emailClaim | default "" | trim) }}{{ $shape = append $shape "openwebui.oidc.emailClaim" }}{{ end -}}
{{- if not ($oidc.usernameClaim | default "" | trim) }}{{ $shape = append $shape "openwebui.oidc.usernameClaim" }}{{ end -}}
{{- if not ($oidc.scopes | default "" | trim) }}{{ $shape = append $shape "openwebui.oidc.scopes" }}{{ end -}}
{{- if $shape -}}
{{- fail (printf "Open WebUI settings must not be empty or null: %s (a null port would open the IdP egress rule to every TCP port)." (join ", " $shape)) -}}
{{- end -}}
{{- /* The IdP issues the baseline role signed-in to every user (docs/deploy.md,
AD FS), so it, or *, in a role list would admit every signed-in user. */ -}}
{{- range $list := list ($oidc.allowedRoles | toString) ($oidc.adminRoles | toString) -}}
{{- range $role := splitList "," $list -}}
{{- if or (eq $role "*") (eq $role "signed-in") -}}
{{- fail "openwebui.oidc.allowedRoles and adminRoles must not contain * or the baseline role signed-in (every signed-in user carries it, so removing a user from the role groups would revoke nothing)" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- /* A fixed message, never the value: a schema pattern would make Helm print
the rejected value (a pasted key included). */ -}}
{{- with $oidc.caBundle -}}
{{- if not (regexMatch "^\\s*(-----BEGIN CERTIFICATE-----\\r?\\n[A-Za-z0-9+/=\\r\\n]+-----END CERTIFICATE-----\\s*)+$" (toString .)) -}}
{{- fail "openwebui.oidc.caBundle must hold only PEM certificates (-----BEGIN CERTIFICATE----- blocks, no key or other text); the value is not shown" -}}
{{- end -}}
{{- end -}}
{{- if not $o.retentionDays -}}
{{- fail "openwebui.retentionDays is required when openwebui.enabled=true: the purge sidecar enforces the chat retention window (ADR-0007 S2)" -}}
{{- end -}}
{{- if not (.Files.Get "files/openwebui/docs_pipe.py") -}}
{{- fail "openwebui.enabled=true needs the repository-owned docs Pipe (#1072) at charts/rosetta/files/openwebui/docs_pipe.py; refusing a front end without its only model" -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/*
`replace` removes each optional block by exact text: the defines below must stay
byte-identical to their blocks in files/openwebui/proxy.nginx.conf (tests pin it).
*/}}
{{- define "rosetta.openwebuiProxyConf" -}}
{{- $conf := .Files.Get "files/openwebui/proxy.nginx.conf" -}}
{{- if not (include "rosetta.openwebuiRatings" .) -}}
{{- $conf = replace (include "rosetta.openwebuiRatingsAllow" .) "" $conf -}}
{{- end -}}
{{- if not (include "rosetta.chatImages" .) -}}
{{- $conf = replace (include "rosetta.openwebuiChatImagesLocation" .) "" $conf -}}
{{- end -}}
{{- /* chat.message_max_chars of limits.yaml: 8 bytes for each character, in whole MiB. The shipped 131072
     characters are the file's 1m. An unsaved or an edited chat sends a message two or three times in
     one request, and a Hebrew letter is 2 bytes. The chat-images location holds the same text. */ -}}
{{- with dig "openwebui" "RAG_CHAT_MAX_BODY_CHARS" 0 (.Values.limits | default dict) -}}
{{- $mib := add 1 (div (sub (mul 8 (int64 .)) 1) 1048576) -}}
{{- $conf = replace "client_max_body_size 1m;" (printf "client_max_body_size %dm;" $mib) $conf -}}
{{- $conf = replace "client_max_body_size 55m;" (printf "client_max_body_size %dm;" (add 54 $mib)) $conf -}}
{{- end -}}
{{- /* The proxy's 600 s idle limits never undercut the Route's timeout (ROUTE_TIMEOUT_S):
     above 600 s both take its value, after the removals above, whose text holds them too. */ -}}
{{- if include "rosetta.liveSourceForSome" . -}}
{{- $map := "        default $owui_installer_allowed;\n" -}}
{{- $conf = replace $map (printf "%s%s" $map (include "rosetta.openwebuiShareDeny" .)) $conf -}}
{{- end -}}
{{- $route := int .Values.route.timeoutSeconds -}}
{{- if gt $route 600 -}}
{{- $conf = replace "proxy_read_timeout 600s;" (printf "proxy_read_timeout %ds;" $route) $conf -}}
{{- $conf = replace "proxy_send_timeout 600s;" (printf "proxy_send_timeout %ds;" $route) $conf -}}
{{- end -}}
{{- $conf -}}
{{- end -}}

{{/* First in the allow-list map, where the first matching regex wins. DELETE of one's own shares
     (/api/v1/chats/share/all) and the list of them stay. */}}
{{- define "rosetta.openwebuiShareDeny" -}}
{{- print `        # No chat is shared while a live source is on for only some of the
        # people who may sign in (docs/deploy.md#tool-groups): links and grants
        # made earlier are refused too.
        ~^/s(/|$) 0;
        ~^/api/v1/chats/share/(?!all$) 0;
        ~^/api/v1/chats/shared/[^/]+/access 0;
        ~^/api/v1/chats/[^/]+/(share|clone/shared)(/|$) 0;
` -}}
{{- end -}}

{{/* The one owner of the Open WebUI chat-images switch: the Open WebUI env and the proxy body cap read it. */}}
{{- define "rosetta.chatImages" -}}
{{- $reasoning := (.Values.models).reasoning | default dict -}}
{{- $on := eq (toString $reasoning.chatImagesEnabled) "true" -}}
{{- /* Several models: on when any reads images; the docs Pipe refuses them for the others. */ -}}
{{- range (($reasoning.otherModels | default dict).models | default list) -}}
{{- if eq (toString .settings.CHAT_IMAGES_ENABLED) "true" -}}{{- $on = true -}}{{- end -}}
{{- end -}}
{{- if and .Values.openwebui.enabled $on -}}
true
{{- end -}}
{{- end -}}

{{- define "rosetta.openwebuiChatImagesLocation" -}}
{{- print `
        # Pasted images (#1287), rendered only while chat images are on. The
        # browser resends every earlier image of a temporary chat each turn, so
        # the completions body carries the conversation's images: 8 images
        # (decision 7) x ceil(5242880 * 4 / 3) base64 bytes = 53.3 MiB, plus
        # the 1 MiB text cap above, is 54.3 MiB; rounded up to 55m. Every
        # directive of "location /" is repeated, the allow-list check included,
        # so the allow-list (E1) is unchanged: only this path's body cap grows.
        location = /api/chat/completions {
            client_max_body_size 55m;
            if ($owui_allowed = 0) {
                return 403 "denied\n";
            }
            proxy_pass http://owui_upstream;
            proxy_http_version 1.1;
            proxy_set_header Host $http_host;
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header X-Forwarded-Proto https;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection $owui_connection;
            proxy_buffering off;
            proxy_read_timeout 600s;
            proxy_send_timeout 600s;
        }
` -}}
{{- end -}}

{{- define "rosetta.openwebuiRatingsAllow" -}}
{{- print "        # The repository rating Action's two buttons only (#1255): the handler\n" -}}
{{- print "        # checks the Function is an active, surfaced Action; its id is fixed.\n" -}}
{{- print "        ~^/api/chat/actions/mainframe_rag_rating\\.(up|down)$ 1;\n" -}}
{{- end -}}


{{/*
Team-tool gateways (ADR-0010): one switch helper per gateway; teamGateways
lists the enabled ones as JSON specs that the shared templates range over.
*/}}
{{- define "rosetta.splunkGatewayConfigPath" -}}/etc/mainframe-rag/splunk-gateway{{- end -}}

{{/*
Who may use a live source (docs/agent.md#tool-groups): the operator's *_TOOL_GROUPS tunable, as a
JSON list. The agent permits a source to these groups only, and a Team model's tool server is
granted to them. Refused here: a source that is on with no group named, an Open WebUI admin role
outside the groups (an admin can install code in that pod), and no signed group statement, without
which the agent permits nobody. Sign-in may be wider. Messages name keys, never groups or roles.
Arguments: root (the chart context), source (zos, splunk or gitlab), switch (its enabling value).
*/}}
{{- define "rosetta.toolGroups" -}}
{{- $key := printf "%s_TOOL_GROUPS" (upper .source) -}}
{{- $raw := toString (dig "agent" $key "" (.root.Values.tunables | default dict)) -}}
{{- if not $raw -}}
{{- fail (printf "%s=true refused without tunables.agent.%s: a live source is permitted only to the Open WebUI groups the operator names, and to nobody by default. Set %s in airgap.env, or turn the source off (docs/deploy.md#tool-groups)" .switch $key $key) -}}
{{- end -}}
{{- $groups := splitList "," $raw -}}
{{- range $role := splitList "," (toString ((.root.Values.openwebui.oidc | default dict).adminRoles | default "")) -}}
{{- if and (trim $role) (not (has (trim $role) $groups)) -}}
{{- fail (printf "%s=true refused: every role in openwebui.oidc.adminRoles must be listed in tunables.agent.%s, because an Open WebUI admin can install code in that pod and reach the source whatever is granted; names are not shown (docs/deploy.md#tool-groups)" $.switch $key) -}}
{{- end -}}
{{- end -}}
{{- if not (.root.Values.groupStatement | default dict).secretName -}}
{{- fail (printf "%s=true refused without groupStatement.secretName: the agent permits a live source by the signed statement of the user's groups (docs/agent.md#user-groups), and nobody without it" .switch) -}}
{{- end -}}
{{- toJson $groups -}}
{{- end -}}

{{/*
Whether a live source is on for only part of the people who may sign in: a sign-in role that is
not among the source's groups. Their chats may hold live text, so no chat is shared then: the two
sharing values are refused, and the proxy refuses the share routes, for links made earlier too.
*/}}
{{- define "rosetta.liveSourceForSome" -}}
{{- if .Values.openwebui.enabled -}}
{{- $sources := dict "zos" (dict "on" (include "rosetta.zosReadEnabled" .) "switch" "zosRead.enabled") "splunk" (dict "on" (include "rosetta.splunkGatewayEnabled" .) "switch" "teamTools.splunk.enabled") "gitlab" (dict "on" (include "rosetta.gitlabGatewayEnabled" .) "switch" "teamTools.gitlab.enabled") -}}
{{- $some := false -}}
{{- range $source, $s := $sources -}}
{{- if $s.on -}}
{{- $groups := include "rosetta.toolGroups" (dict "root" $ "source" $source "switch" $s.switch) | fromJsonArray -}}
{{- range $role := splitList "," (toString (($.Values.openwebui.oidc | default dict).allowedRoles | default "")) -}}
{{- if and (trim $role) (not (has (trim $role) $groups)) -}}{{- $some = true -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $some -}}
{{- if or .Values.openwebui.chats.share .Values.openwebui.chats.shareWithAllUsers -}}
{{- fail "openwebui.chats.share and openwebui.chats.shareWithAllUsers are refused while a live source (z/OS, Splunk or GitLab) is on for only some of the people who may sign in: a shared chat would show live text to people outside the source's groups (docs/deploy.md#tool-groups)" -}}
{{- end -}}
true
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "rosetta.splunkGatewayEnabled" -}}
{{- $t := .Values.teamTools | default dict -}}
{{- $s := $t.splunk | default dict -}}
{{- if $s.enabled -}}
{{- if not .Values.openwebui.enabled -}}
{{- fail "teamTools.splunk.enabled=true requires openwebui.enabled=true: the gateway is offered only through an Open WebUI Team model (ADR-0010 TD1)" -}}
{{- end -}}
{{- $mode := $s.authMode | default "" -}}
{{- if not (has $mode (list "oidc" "bearer")) -}}
{{- fail "teamTools.splunk.authMode must be oidc or bearer" -}}
{{- end -}}
{{- $groups := include "rosetta.toolGroups" (dict "root" . "source" "splunk" "switch" "teamTools.splunk.enabled") | fromJsonArray -}}
{{- $model := $t.model | default dict -}}
{{- $missing := list -}}
{{- if not $s.secretName }}{{ $missing = append $missing "teamTools.splunk.secretName" }}{{ end -}}
{{- if not ($s.config | default "" | trim) }}{{ $missing = append $missing "teamTools.splunk.config" }}{{ end -}}
{{- if not ($s.caBundle | default "" | trim) }}{{ $missing = append $missing "teamTools.splunk.caBundle" }}{{ end -}}
{{- if not ($s.splunkEgress | default dict).cidrs }}{{ $missing = append $missing "teamTools.splunk.splunkEgress.cidrs" }}{{ end -}}
{{- if and (eq $mode "oidc") (not ($s.idpEgress | default dict).cidrs) }}{{ $missing = append $missing "teamTools.splunk.idpEgress.cidrs" }}{{ end -}}
{{- /* The LiteLLM addresses turn the Team model on; a gateway only the agent calls needs none. */ -}}
{{- $listed := (.Values.toolResearch | default dict).tools | default list -}}
{{- if not (or ($model.egress | default dict).cidrs (has "splunk_search" $listed)) }}{{ $missing = append $missing "teamTools.model.egress.cidrs" }}{{ end -}}
{{- if not .Values.models.reasoning.baseUrl }}{{ $missing = append $missing "models.reasoning.baseUrl" }}{{ end -}}
{{- if not .Values.models.reasoning.model }}{{ $missing = append $missing "models.reasoning.model" }}{{ end -}}
{{- if not .Values.gateway.apiKeySecretName }}{{ $missing = append $missing "gateway.apiKeySecretName" }}{{ end -}}
{{- if $missing -}}
{{- fail (printf "teamTools.splunk.enabled=true but required inputs are missing: %s. Set them, or leave the gateway off (SPLUNK_GATEWAY_ENABLED=false in airgap.env)." (join ", " $missing)) -}}
{{- end -}}
{{- $shape := list -}}
{{- if not ($s.splunkEgress | default dict).port }}{{ $shape = append $shape "teamTools.splunk.splunkEgress.port" }}{{ end -}}
{{- if and (eq $mode "oidc") (not ($s.idpEgress | default dict).port) }}{{ $shape = append $shape "teamTools.splunk.idpEgress.port" }}{{ end -}}
{{- if not ($model.egress | default dict).port }}{{ $shape = append $shape "teamTools.model.egress.port" }}{{ end -}}
{{- if not ($model.apiKeySecretKey | default "") }}{{ $shape = append $shape "teamTools.model.apiKeySecretKey" }}{{ end -}}
{{- if $shape -}}
{{- fail (printf "Team-tool settings must not be empty or null: %s (a null port would open the egress rule to every TCP port)." (join ", " $shape)) -}}
{{- end -}}
{{- /* ADR-0010 TD3: the Team model reads Open WebUI's own per-leg key, never the
shared key or another leg's. */ -}}
{{- if has ($model.apiKeySecretKey | default "") (compact (list .Values.gateway.apiKeySecretKey "llm-api-key" "embed-api-key" "rerank-api-key" "context-llm-api-key")) -}}
{{- fail "teamTools.model.apiKeySecretKey must name Open WebUI's own LiteLLM key (ADR-0010 TD3), not the shared gateway.apiKeySecretKey or another model leg's key" -}}
{{- end -}}
{{- if and .Values.gateway.caConfigMapName (.Values.openwebui.oidc | default dict).caBundle -}}
{{- fail "teamTools.splunk.enabled=true with gateway.caConfigMapName: Open WebUI then trusts that complete bundle to reach LiteLLM, so put the IdP CA into it and leave openwebui.oidc.caBundle unset (OPENWEBUI_IDP_CA_FILE)" -}}
{{- end -}}
{{- if not (regexMatch "^\\s*(-----BEGIN CERTIFICATE-----\\r?\\n[A-Za-z0-9+/=\\r\\n]+-----END CERTIFICATE-----\\s*)+$" (toString $s.caBundle)) -}}
{{- fail "teamTools.splunk.caBundle must hold only PEM certificates (-----BEGIN CERTIFICATE----- blocks, no key or other text); the value is not shown" -}}
{{- end -}}
{{- /* The configuration is the site's file; the chart checks only what ties it
to this render. The gateway checks the rest at start (exit 2 names the key). */ -}}
{{- $cfg := fromJson (toString $s.config) -}}
{{- if or (not (kindIs "map" $cfg)) (hasKey $cfg "Error") -}}
{{- fail "teamTools.splunk.config must be one JSON object (the gateway configuration file); the value is not shown" -}}
{{- end -}}
{{- if ne (toString $cfg.gateway) "splunk" -}}
{{- fail "teamTools.splunk.config: key gateway must be \"splunk\"" -}}
{{- end -}}
{{- $backend := $cfg.backend | default dict -}}
{{- if not (kindIs "map" $backend) }}{{ $backend = dict }}{{ end -}}
{{- if ne (toString $backend.ca_file) (printf "%s/ca-bundle.crt" (include "rosetta.splunkGatewayConfigPath" .)) -}}
{{- fail (printf "teamTools.splunk.config: backend.ca_file must be %s/ca-bundle.crt, where the chart mounts teamTools.splunk.caBundle" (include "rosetta.splunkGatewayConfigPath" .)) -}}
{{- end -}}
{{- if and (eq $mode "oidc") (not $cfg.auth) -}}
{{- fail "teamTools.splunk.config: key auth is required in oidc mode" -}}
{{- end -}}
{{- if eq $mode "oidc" -}}
{{- range $name := (($cfg.auth).allowed_groups | default list) -}}
{{- if not (has (toString $name) $groups) -}}
{{- fail "teamTools.splunk.config: auth.allowed_groups must name only groups of tunables.agent.SPLUNK_TOOL_GROUPS: the gateway would admit others by their own token; names are not shown" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- with $cfg.token_exchange -}}
{{- if ne (toString (. | default dict).client_secret_env) "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET" -}}
{{- fail "teamTools.splunk.config: token_exchange.client_secret_env must be SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET (the chart feeds it from the Secret's token-exchange-client-secret)" -}}
{{- end -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{- define "rosetta.gitlabGatewayConfigPath" -}}/etc/mainframe-rag/gitlab-gateway{{- end -}}

{{- define "rosetta.gitlabGatewayEnabled" -}}
{{- $t := .Values.teamTools | default dict -}}
{{- $s := $t.gitlab | default dict -}}
{{- if $s.enabled -}}
{{- if not .Values.openwebui.enabled -}}
{{- fail "teamTools.gitlab.enabled=true requires openwebui.enabled=true: the gateway is offered only through an Open WebUI Team model (ADR-0010 TD1)" -}}
{{- end -}}
{{- $mode := $s.authMode | default "" -}}
{{- if not (has $mode (list "oidc" "bearer")) -}}
{{- fail "teamTools.gitlab.authMode must be oidc or bearer" -}}
{{- end -}}
{{- $groups := include "rosetta.toolGroups" (dict "root" . "source" "gitlab" "switch" "teamTools.gitlab.enabled") | fromJsonArray -}}
{{- $model := $t.model | default dict -}}
{{- $missing := list -}}
{{- if not $s.secretName }}{{ $missing = append $missing "teamTools.gitlab.secretName" }}{{ end -}}
{{- if not ($s.config | default "" | trim) }}{{ $missing = append $missing "teamTools.gitlab.config" }}{{ end -}}
{{- if not ($s.caBundle | default "" | trim) }}{{ $missing = append $missing "teamTools.gitlab.caBundle" }}{{ end -}}
{{- if not ($s.gitlabEgress | default dict).cidrs }}{{ $missing = append $missing "teamTools.gitlab.gitlabEgress.cidrs" }}{{ end -}}
{{- if and (eq $mode "oidc") (not ($s.idpEgress | default dict).cidrs) }}{{ $missing = append $missing "teamTools.gitlab.idpEgress.cidrs" }}{{ end -}}
{{- /* The LiteLLM addresses turn the Team model on; a gateway only the agent calls needs none. */ -}}
{{- if not (or ($model.egress | default dict).cidrs (fromJson (include "rosetta.toolsBySource" .)).gitlab) }}{{ $missing = append $missing "teamTools.model.egress.cidrs" }}{{ end -}}
{{- if not .Values.models.reasoning.baseUrl }}{{ $missing = append $missing "models.reasoning.baseUrl" }}{{ end -}}
{{- if not .Values.models.reasoning.model }}{{ $missing = append $missing "models.reasoning.model" }}{{ end -}}
{{- if not .Values.gateway.apiKeySecretName }}{{ $missing = append $missing "gateway.apiKeySecretName" }}{{ end -}}
{{- if $missing -}}
{{- fail (printf "teamTools.gitlab.enabled=true but required inputs are missing: %s. Set them, or leave the gateway off (GITLAB_GATEWAY_ENABLED=false in airgap.env)." (join ", " $missing)) -}}
{{- end -}}
{{- $shape := list -}}
{{- if not ($s.gitlabEgress | default dict).port }}{{ $shape = append $shape "teamTools.gitlab.gitlabEgress.port" }}{{ end -}}
{{- if and (eq $mode "oidc") (not ($s.idpEgress | default dict).port) }}{{ $shape = append $shape "teamTools.gitlab.idpEgress.port" }}{{ end -}}
{{- if not ($model.egress | default dict).port }}{{ $shape = append $shape "teamTools.model.egress.port" }}{{ end -}}
{{- if not ($model.apiKeySecretKey | default "") }}{{ $shape = append $shape "teamTools.model.apiKeySecretKey" }}{{ end -}}
{{- if $shape -}}
{{- fail (printf "Team-tool settings must not be empty or null: %s (a null port would open the egress rule to every TCP port)." (join ", " $shape)) -}}
{{- end -}}
{{- /* ADR-0010 TD3: the Team model reads Open WebUI's own per-leg key, never the
shared key or another leg's. */ -}}
{{- if has ($model.apiKeySecretKey | default "") (compact (list .Values.gateway.apiKeySecretKey "llm-api-key" "embed-api-key" "rerank-api-key" "context-llm-api-key")) -}}
{{- fail "teamTools.model.apiKeySecretKey must name Open WebUI's own LiteLLM key (ADR-0010 TD3), not the shared gateway.apiKeySecretKey or another model leg's key" -}}
{{- end -}}
{{- if and .Values.gateway.caConfigMapName (.Values.openwebui.oidc | default dict).caBundle -}}
{{- fail "teamTools.gitlab.enabled=true with gateway.caConfigMapName: Open WebUI then trusts that complete bundle to reach LiteLLM, so put the IdP CA into it and leave openwebui.oidc.caBundle unset (OPENWEBUI_IDP_CA_FILE)" -}}
{{- end -}}
{{- if not (regexMatch "^\\s*(-----BEGIN CERTIFICATE-----\\r?\\n[A-Za-z0-9+/=\\r\\n]+-----END CERTIFICATE-----\\s*)+$" (toString $s.caBundle)) -}}
{{- fail "teamTools.gitlab.caBundle must hold only PEM certificates (-----BEGIN CERTIFICATE----- blocks, no key or other text); the value is not shown" -}}
{{- end -}}
{{- /* The configuration is the site's file; the chart checks only what ties it
to this render. The gateway checks the rest at start (exit 2 names the key). */ -}}
{{- $cfg := fromJson (toString $s.config) -}}
{{- if or (not (kindIs "map" $cfg)) (hasKey $cfg "Error") -}}
{{- fail "teamTools.gitlab.config must be one JSON object (the gateway configuration file); the value is not shown" -}}
{{- end -}}
{{- if ne (toString $cfg.gateway) "gitlab" -}}
{{- fail "teamTools.gitlab.config: key gateway must be \"gitlab\"" -}}
{{- end -}}
{{- $backend := $cfg.backend | default dict -}}
{{- if not (kindIs "map" $backend) }}{{ $backend = dict }}{{ end -}}
{{- if ne (toString $backend.ca_file) (printf "%s/ca-bundle.crt" (include "rosetta.gitlabGatewayConfigPath" .)) -}}
{{- fail (printf "teamTools.gitlab.config: backend.ca_file must be %s/ca-bundle.crt, where the chart mounts teamTools.gitlab.caBundle" (include "rosetta.gitlabGatewayConfigPath" .)) -}}
{{- end -}}
{{- if and (eq $mode "oidc") (not $cfg.auth) -}}
{{- fail "teamTools.gitlab.config: key auth is required in oidc mode" -}}
{{- end -}}
{{- if eq $mode "oidc" -}}
{{- range $name := (($cfg.auth).allowed_groups | default list) -}}
{{- if not (has (toString $name) $groups) -}}
{{- fail "teamTools.gitlab.config: auth.allowed_groups must name only groups of tunables.agent.GITLAB_TOOL_GROUPS: the gateway would admit others by their own token; names are not shown" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- with $cfg.token_exchange -}}
{{- if ne (toString (. | default dict).client_secret_env) "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET" -}}
{{- fail "teamTools.gitlab.config: token_exchange.client_secret_env must be GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET (the chart feeds it from the Secret's token-exchange-client-secret)" -}}
{{- end -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{- define "rosetta.teamGateways" -}}
{{- $out := list -}}
{{- if include "rosetta.splunkGatewayEnabled" . -}}
{{- $s := .Values.teamTools.splunk -}}
{{- $out = append $out (dict
  "name" "splunk"
  "title" "Splunk"
  "description" "Read-only Splunk searches from site templates (team gateway)"
  "module" "rosetta.gateways.splunk"
  "configPath" (include "rosetta.splunkGatewayConfigPath" .)
  "authMode" $s.authMode
  "authModeEnv" "SPLUNK_AUTH_MODE"
  "tokenEnv" "SPLUNK_MCP_TOKEN"
  "tokenKey" "splunk-mcp-token"
  "bearerEnv" "SPLUNK_GATEWAY_BEARER_SECRET"
  "exchangeEnv" "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"
  "secretName" $s.secretName
  "config" $s.config
  "caBundle" $s.caBundle
  "backendEgress" $s.splunkEgress
  "idpEgress" $s.idpEgress
  "resources" $s.resources) -}}
{{- end -}}
{{- if include "rosetta.gitlabGatewayEnabled" . -}}
{{- $s := .Values.teamTools.gitlab -}}
{{- $out = append $out (dict
  "name" "gitlab"
  "title" "GitLab"
  "description" "Read-only GitLab projects, merge requests, issues and pipelines (team gateway)"
  "module" "rosetta.gateways.gitlab"
  "configPath" (include "rosetta.gitlabGatewayConfigPath" .)
  "authMode" $s.authMode
  "authModeEnv" "GITLAB_AUTH_MODE"
  "tokenEnv" "GITLAB_TOKEN"
  "tokenKey" "gitlab-token"
  "bearerEnv" "GITLAB_GATEWAY_BEARER_SECRET"
  "exchangeEnv" "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"
  "secretName" $s.secretName
  "config" $s.config
  "caBundle" $s.caBundle
  "backendEgress" $s.gitlabEgress
  "idpEgress" $s.idpEgress
  "resources" $s.resources) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
v0.13.4 reads a bearer key only inline, so it is the dependent-variable reference
$(ROSETTA_<NAME>_GATEWAY_KEY) and the manifest never holds it. config is always an
object (null crashes v0.13.4 at start); empty access_grants are admin-only. v0.13.4 grants by
group id, which the chart cannot know: files/openwebui/tool_grants.py fills the grants at start
from the group names (rosetta.teamToolGroups).
*/}}
{{- define "rosetta.teamToolServerConnections" -}}
{{- $conns := list -}}
{{- range $g := (include "rosetta.teamGateways" . | fromJsonArray) -}}
{{- $bearer := eq $g.authMode "bearer" -}}
{{- $conns = append $conns (dict
  "type" "mcp"
  "url" (printf "http://rag-%s-gateway:8080/mcp" $g.name)
  "path" ""
  "auth_type" (ternary "bearer" "system_oauth" $bearer)
  "key" (ternary (printf "$(ROSETTA_%s_GATEWAY_KEY)" (upper $g.name)) "" $bearer)
  "config" (dict "enable" true "access_grants" list)
  "info" (dict "id" $g.name "name" $g.title "description" $g.description)) -}}
{{- end -}}
{{- toJson $conns -}}
{{- end -}}

{{/* Whether Open WebUI calls the gateways itself, for a Team model (ADR-0010): only while the
     operator gave the LiteLLM addresses that model needs. Without them a gateway has one caller,
     the agent: no tool server, no model connection and no path from the Open WebUI pod renders. */}}
{{- define "rosetta.teamModels" -}}
{{- if and (include "rosetta.teamGateways" . | fromJsonArray) (((.Values.teamTools | default dict).model | default dict).egress | default dict).cidrs -}}true{{- end -}}
{{- end -}}

{{/* The group names each Team tool server is granted to, by its connection id. */}}
{{- define "rosetta.teamToolGroups" -}}
{{- $out := dict -}}
{{- range $g := (include "rosetta.teamGateways" . | fromJsonArray) -}}
{{- $_ := set $out $g.name (include "rosetta.toolGroups" (dict "root" $ "source" $g.name "switch" (printf "teamTools.%s.enabled" $g.name)) | fromJsonArray) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
The one owner of the chart's z/OS render refusals (ADR-0012 D3-D7); messages name keys,
never values. Admin roles are checked too: an admin role alone signs a user in.
*/}}
{{- define "rosetta.zosBridgeCaPath" -}}/etc/rosetta/mcp-ftp{{- end -}}

{{/*
The z/OS connectors as a JSON list: zosRead itself for a site with one z/OS user, else each entry of
zosRead.connectors laid over it. `name` names the objects.
*/}}
{{- define "rosetta.zosConnectors" -}}
{{- $z := .Values.zosRead | default dict -}}
{{- $out := list -}}
{{- range $z.connectors | default list -}}
{{- $out = append $out (mergeOverwrite (deepCopy (omit $z "connectors")) (deepCopy .) (dict "name" (printf "rag-mcp-ftp-%s" .id))) -}}
{{- end -}}
{{- if not $out -}}
{{- $out = list (merge (dict "name" "rag-mcp-ftp") (deepCopy $z)) -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/* "true" when a connector may run jobs on a test system (ADR-0027). */}}
{{- define "rosetta.zosJobs" -}}
{{- range (.Values.zosRead | default dict).connectors | default list -}}
{{- if .jobs }}true{{ end -}}
{{- end -}}
{{- end -}}

{{/* "true" where the worker that reaches goals runs (ADR-0029): its Secret is named, and a dry run would test nothing. */}}
{{- define "rosetta.goals" -}}
{{- if (.Values.goals | default dict).secretName -}}
{{- $programs := false -}}
{{- range (.Values.zosRead | default dict).connectors | default list -}}
{{- if (.jobs | default dict).programs }}{{ $programs = true }}{{ end -}}
{{- end -}}
{{- if not (and $programs (include "rosetta.zosReadEnabled" .)) -}}
{{- fail "goals.secretName needs zosRead.enabled and a connector with jobs.programs: the worker has its programs tested there" -}}
{{- end -}}
{{- if not .Values.zosRead.dryRun -}}true{{- end -}}
{{- end -}}
{{- end -}}

{{/* The pods that hold the bearers of the live sources, as peers of a network policy. */}}
{{- define "rosetta.readerPeers" -}}
- podSelector:
    matchLabels:
      app: rag-agent
{{- if include "rosetta.goals" . }}
- podSelector:
    matchLabels:
      app: rag-goals
{{- end }}
{{- end -}}

{{- define "rosetta.zosReadEnabled" -}}
{{- if (.Values.zosRead | default dict).enabled -}}
{{- $root := . -}}
{{- $seen := list -}}
{{- /* Every rule below holds for each connector. */ -}}
{{- range $z := include "rosetta.zosConnectors" $root | fromJsonArray -}}
{{- with $root -}}
{{- if $z.id -}}
{{- if or (not $z.systems) (not $z.groups) -}}
{{- fail "zosRead.connectors: each entry must name its systems and the groups that may use it" -}}
{{- end -}}
{{- $names := list (printf "connector %s" $z.id) (printf "Secret %s" $z.secretName) (printf "Secret %s" ($z.bridgeToken | default dict).secretName) -}}
{{- range $names -}}
{{- if has . $seen -}}
{{- fail "zosRead.connectors: a name or a Secret stands twice: each z/OS user and each token has a Secret of its own" -}}
{{- end -}}
{{- $seen = append $seen . -}}
{{- end -}}
{{- with $z.jobs -}}
{{- if not (has .system $z.systems) -}}
{{- fail "zosRead.connectors: jobs.system must be one of the systems of its entry" -}}
{{- end -}}
{{- end -}}
{{- if ne (join "," ($z.securityProductDecides | default list | sortAlpha)) "datasets,jobs" -}}
{{- fail "zosRead.connectors needs zosRead.securityProductDecides [datasets, jobs]: with several systems the security product's profile of each z/OS user alone decides what is read" -}}
{{- end -}}
{{- end -}}
{{- $guard := "z/OS reads are limited to signed-in team members (ADR-0012 D3 guard (c)); change it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- if not .Values.networkPolicy.enabled -}}
{{- fail (printf "zosRead.enabled=true refused with networkPolicy.enabled=false (AGENT_NETWORK_POLICY): %s" $guard) -}}
{{- end -}}
{{- if .Values.networkPolicy.allowedNamespaces -}}
{{- fail (printf "zosRead.enabled=true refused with networkPolicy.allowedNamespaces set (AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES): %s" $guard) -}}
{{- end -}}
{{- if .Values.openwebui.enabled -}}
{{- /* ADR-0012 D3(d): the Pipe's "RAG_ZOS_AUDIT_TAG" literal marks the audit-tag
code; without it reads would be unattributed. */ -}}
{{- if not (contains "\"RAG_ZOS_AUDIT_TAG\"" (.Files.Get "files/openwebui/docs_pipe.py")) -}}
{{- fail "zosRead.enabled=true refused: the docs Pipe this chart ships has no z/OS audit tag (ADR-0012 D3(d)), so reads would be unattributed. z/OS reads need a release whose Pipe carries it (#1397); until then keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- end -}}
{{- $audit := $z.auditKey | default dict -}}
{{- if not $audit.secretName -}}
{{- fail "zosRead.enabled=true refused without zosRead.auditKey.secretName: the docs Pipe tags every agent call with a keyed audit tag (ADR-0012 D3(d)) and answers nothing without its key. Create the Secret and set it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- end -}}
{{- if eq (toString $audit.secretName) (toString $z.secretName) -}}
{{- fail "zosRead.auditKey.secretName must not be zosRead.secretName: the Open WebUI pod must not reference the Secret that holds the z/OS ID" -}}
{{- end -}}
{{- if not $audit.key -}}
{{- fail "zosRead.auditKey.key must not be empty" -}}
{{- end -}}
{{- $_ := include "rosetta.toolGroups" (dict "root" . "source" "zos" "switch" "zosRead.enabled") -}}
{{- else if not $z.dryRun -}}
{{- fail "zosRead.enabled=true with openwebui.enabled=false is accepted only with zosRead.dryRun=true: live reads need the docs Pipe's sign-in role list and audit tag (ADR-0012 D3). Set ZOS_READ_DRY_RUN=true, or turn Open WebUI on" -}}
{{- end -}}
{{- $token := $z.bridgeToken | default dict -}}
{{- if not $token.secretName -}}
{{- fail "zosRead.enabled=true refused without zosRead.bridgeToken.secretName: the bridge admits only callers with its bearer (ADR-0012 D4). Create the Secret (key bridge-token) and set it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- end -}}
{{- if or (eq (toString $token.secretName) (toString $z.secretName)) (eq (toString $token.secretName) (toString (($z.auditKey | default dict).secretName))) -}}
{{- fail "zosRead.bridgeToken.secretName must differ from zosRead.secretName and zosRead.auditKey.secretName: the bearer has its own Secret, rotation and readers" -}}
{{- end -}}
{{- /* Required even for a dry run without Open WebUI (a direct caller holds it). */ -}}
{{- $pipe := $z.pipeSecret | default dict -}}
{{- if not $pipe.secretName -}}
{{- fail "zosRead.enabled=true refused without zosRead.pipeSecret.secretName: the agent reads z/OS only for requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key pipe-secret) and set it, or keep z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)" -}}
{{- end -}}
{{- if has (toString $pipe.secretName) (list (toString $z.secretName) (toString $token.secretName) (toString (($z.auditKey | default dict).secretName))) -}}
{{- fail "zosRead.pipeSecret.secretName must differ from zosRead.secretName, zosRead.bridgeToken.secretName and zosRead.auditKey.secretName: the Pipe secret has its own Secret, rotation and readers" -}}
{{- end -}}
{{- /* A connector that reads over z/OSMF: always over TLS, one port, no passive range. */ -}}
{{- $zosmf := eq ($z.connection | default "ftp") "zosmf" -}}
{{- $f := (ternary $z.zosmf $z.ftp $zosmf) | default dict -}}
{{- $at := ternary "zosRead.connectors[].zosmf" "zosRead.ftp" $zosmf -}}
{{- $pp := $f.passivePorts | default dict -}}
{{- $mode := ternary "zosmf" ($f.transportMode | default "") $zosmf -}}
{{- if not (has $mode (list "ftps" "plain" "zosmf")) -}}
{{- fail "zosRead.ftp.transportMode must be ftps or plain: the operator pins the transport, with no fallback (ADR-0012 D5)" -}}
{{- end -}}
{{- $missing := list -}}
{{- if not $z.secretName }}{{ $missing = append $missing "zosRead.secretName" }}{{ end -}}
{{- /* The security product alone decides (ADR-0012 D2 as proposed 2026-12-22) only where the
operator said so, never through an empty list, and never beside a list of the same kind. */ -}}
{{- $open := $z.securityProductDecides | default list -}}
{{- if or (and (has "datasets" $open) (or $z.datasetAllowlist $z.libraryAllowlist)) (and (has "jobs" $open) (or $z.jesJobnamePrefixes $z.jesOwnerPrefixes)) -}}
{{- fail "zosRead.securityProductDecides names a kind (datasets, jobs) that has a list: either the security product alone decides, or a list narrows what it permits" -}}
{{- end -}}
{{- /* Either list admits reads; with both empty the message names the member list. */ -}}
{{- if and (not $z.datasetAllowlist) (not $z.libraryAllowlist) (not (has "datasets" $open)) }}{{ $missing = append $missing "zosRead.datasetAllowlist" }}{{ end -}}
{{- if not $f.host }}{{ $missing = append $missing (printf "%s.host" $at) }}{{ end -}}
{{- if not $f.hostIp }}{{ $missing = append $missing (printf "%s.hostIp" $at) }}{{ end -}}
{{- if and (not $zosmf) (or (not $pp.first) (not $pp.last)) }}{{ $missing = append $missing "zosRead.ftp.passivePorts" }}{{ end -}}
{{- if and (ne $mode "plain") (not ($f.caBundle | default "" | trim)) }}{{ $missing = append $missing (printf "%s.caBundle" $at) }}{{ end -}}
{{- if $missing -}}
{{- fail (printf "zosRead.enabled=true but required inputs are missing: %s. Set them, or leave z/OS reads off (ZOS_READ_ENABLED=false in airgap.env)." (join ", " $missing)) -}}
{{- end -}}
{{- if and $zosmf (not $f.port) -}}
{{- fail "zosRead.connectors[].zosmf.port must not be empty or null (a null port would open the egress rule to every TCP port)" -}}
{{- end -}}
{{- if and (not $zosmf) (or (not $f.port) (not $f.encoding)) -}}
{{- fail "zosRead.ftp.port and zosRead.ftp.encoding must not be empty or null (a null port would open the egress rule to every TCP port)" -}}
{{- end -}}
{{- if and (not $zosmf) (gt (int $pp.first) (int $pp.last)) -}}
{{- fail "zosRead.ftp.passivePorts.first must not be above zosRead.ftp.passivePorts.last" -}}
{{- end -}}
{{- if and (regexMatch "^([0-9]{1,3}\\.){3}[0-9]{1,3}$" (toString $f.host)) (ne (toString $f.host) (toString $f.hostIp)) -}}
{{- fail (printf "%s.host is an IPv4 address that differs from %s.hostIp: the bridge reaches one z/OS host" $at $at) -}}
{{- end -}}
{{- if and (eq $mode "plain") (not $f.plainAccepted) -}}
{{- fail "zosRead.ftp.transportMode=plain requires zosRead.ftp.plainAccepted=true: the site security owner's written acceptance of plain FTP (ADR-0012 D5)" -}}
{{- end -}}
{{- if and (ne $mode "plain") (not (regexMatch "^\\s*(-----BEGIN CERTIFICATE-----\\r?\\n[A-Za-z0-9+/=\\r\\n]+-----END CERTIFICATE-----\\s*)+$" (toString $f.caBundle))) -}}
{{- fail (printf "%s.caBundle must hold only PEM certificates (-----BEGIN CERTIFICATE----- blocks, no key or other text); the value is not shown" $at) -}}
{{- end -}}
{{- $tools := $z.enabledTools | default list -}}
{{- if not $tools -}}
{{- fail "zosRead.enabledTools must name at least one approved tool (ADR-0012 D7)" -}}
{{- end -}}
{{- $names := fromJson (include "rosetta.toolNames" .) -}}
{{- range $tools -}}
{{- if ne (get $names.source (toString .)) "zos" -}}
{{- fail (printf "zosRead.enabledTools must be a subset of %s" $names.admitted) -}}
{{- end -}}
{{- end -}}
{{- if and (or (has "job_status" $tools) (has "jes_spool_read" $tools)) (not $z.jesJobnamePrefixes) (not $z.jesOwnerPrefixes) (not (has "jobs" $open)) -}}
{{- fail "zosRead.enabledTools names a JES tool but zosRead.jesJobnamePrefixes and zosRead.jesOwnerPrefixes are both empty: the bridge would deny every job" -}}
{{- end -}}
{{- if and (has "member_list" $tools) (not $z.libraryAllowlist) (not (has "datasets" $open)) -}}
{{- fail "zosRead.enabledTools names member_list but zosRead.libraryAllowlist is empty: the bridge would deny every listing" -}}
{{- end -}}
{{- /* ADR-0012 D6 cross-process bounds against rag-mcp-ftp's fixed runtime defaults
     (262144 bytes, 8.0 s). zos-bridge.yaml does not render override env vars for either
     bridge cap, so unrendered bridge fields are refused and agent overrides are checked
     against the bridge's actual runtime bounds. */ -}}
{{- if or (hasKey $f "maxBytes") (hasKey $f "spoolStreamMaxSeconds") -}}
{{- fail "zosRead.enabled=true refused: zosRead.ftp.maxBytes and zosRead.ftp.spoolStreamMaxSeconds are not wired to rag-mcp-ftp (the bridge runs with fixed 262144-byte and 8.0 s bounds; ADR-0012 D6)" -}}
{{- end -}}
{{- $agentTunables := (.Values.tunables | default dict).agent | default dict -}}
{{- if hasKey $agentTunables "ZOWE_MCP_MAX_BYTES" -}}
{{- $rawMaxBytes := index $agentTunables "ZOWE_MCP_MAX_BYTES" -}}
{{- $maxBytesOk := and (or (kindIs "int" $rawMaxBytes) (kindIs "int64" $rawMaxBytes) (kindIs "float64" $rawMaxBytes)) (regexMatch "^[0-9]+(?:\\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$" (toString $rawMaxBytes)) -}}
{{- if $maxBytesOk }}{{- $maxBytesOk = and (eq (floor (float64 $rawMaxBytes)) (float64 $rawMaxBytes)) (ge (int64 $rawMaxBytes) (int64 262144)) -}}{{- end -}}
{{- if not $maxBytesOk -}}
{{- fail "zosRead.enabled=true refused: ZOWE_MCP_MAX_BYTES must be an integer at least MCP_FTP_MAX_BYTES (262144) so the agent's head-only cap never clips the bridge's framed spool tail or END delimiter (ADR-0012 D6)" -}}
{{- end -}}
{{- end -}}
{{- if hasKey $agentTunables "ZOWE_MCP_TIMEOUT_S" -}}
{{- $rawTimeout := index $agentTunables "ZOWE_MCP_TIMEOUT_S" -}}
{{- $timeoutOk := and (or (kindIs "int" $rawTimeout) (kindIs "int64" $rawTimeout) (kindIs "float64" $rawTimeout)) (regexMatch "^[0-9]+(?:\\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$" (toString $rawTimeout)) -}}
{{- if $timeoutOk }}{{- $timeoutOk = gt (float64 $rawTimeout) (float64 8.0) -}}{{- end -}}
{{- if not $timeoutOk -}}
{{- fail "zosRead.enabled=true refused: MCP_FTP_SPOOL_STREAM_MAX_S (8.0) must be strictly below ZOWE_MCP_TIMEOUT_S so the bridge stops streaming before the agent times out the call (ADR-0012 D6)" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/* The tools of tool research: each one's source, and the names as the refusals list them. Written by
scripts/airgap/operator_keys.py --write from src/rosetta/tool_names.py, the agent's own list. */}}
{{- define "rosetta.toolNames" -}}{"source": {"dataset_read": "zos", "manuals_search": "manuals", "splunk_search": "splunk", "read_file": "gitlab", "read_job_log": "gitlab", "member_list": "zos", "job_status": "zos", "jes_spool_read": "zos", "splunk_explore": "splunk", "dataset_list": "zos", "dataset_lines": "zos", "search_code": "gitlab", "list_repository_tree": "gitlab", "list_pipelines": "gitlab", "list_pipeline_jobs": "gitlab", "list_issues": "gitlab", "get_issue": "gitlab", "list_issue_notes": "gitlab", "list_commits": "gitlab", "list_merge_requests": "gitlab", "get_merge_request": "gitlab", "get_merge_request_diffs": "gitlab", "list_projects": "gitlab"}, "all": "dataset_read, manuals_search, splunk_search, read_file, read_job_log, member_list, job_status, jes_spool_read, splunk_explore, dataset_list, dataset_lines, search_code, list_repository_tree, list_pipelines, list_pipeline_jobs, list_issues, get_issue, list_issue_notes, list_commits, list_merge_requests, get_merge_request, get_merge_request_diffs, list_projects", "or": {"zos": "dataset_read, member_list, dataset_list, dataset_lines, job_status or jes_spool_read", "gitlab": "read_file, read_job_log, search_code, list_repository_tree, list_pipelines, list_pipeline_jobs, list_issues, get_issue, list_issue_notes, list_commits, list_merge_requests, get_merge_request, get_merge_request_diffs or list_projects"}, "and": {"zos": "dataset_read, member_list, dataset_list, dataset_lines, job_status and jes_spool_read", "gitlab": "read_file, read_job_log, search_code, list_repository_tree, list_pipelines, list_pipeline_jobs, list_issues, get_issue, list_issue_notes, list_commits, list_merge_requests, get_merge_request, get_merge_request_diffs and list_projects"}, "admitted": "dataset_read, job_status, jes_spool_read (ADR-0012 D7), member_list, dataset_list and dataset_lines (ADR-0012 D2 as amended)"}{{- end -}}

{{/* The listed tools by source, "" for a name that is none. A guard asks for its source, so it holds for every tool of it. */}}
{{- define "rosetta.toolsBySource" -}}
{{- $source := (fromJson (include "rosetta.toolNames" .)).source -}}
{{- $listed := dict -}}
{{- range (.Values.toolResearch | default dict).tools | default list -}}
{{- $of := get $source (toString .) -}}
{{- $_ := set $listed $of (append (get $listed $of | default list) (toString .)) -}}
{{- end -}}
{{- toJson $listed -}}
{{- end -}}

{{/*
The one owner of the chart's tool-research render refusals (ADR-0017 D4, D10); messages name
keys, never values. A tool switch is refused without the mode switch, without the entry's own
Secret and without its source's render guards. dataset_read's guards (the named groups, closed
caller paths, the read's own Secrets) are the z/OS read's, and so are member_list's (the
bridge's library list as well) and job_status's and jes_spool_read's (the bridge's JES prefix
lists as well), so this helper asks that owner
instead of repeating them, and they are all a read in the mode needs beyond the mode's own
secret; the manuals search is the agent's own retrieval and has none; splunk_search's are the
gateway's caller rules (toolResearchSplunkGuards), and the GitLab reads' the
GitLab gateway's (toolResearchGitlabGuards). The entry's audit tag
is keyed by the z/OS read's key while that read is on, so a user has one tag, and by the
entry's own key otherwise.
*/}}
{{- define "rosetta.toolResearchEnabled" -}}
{{- $t := .Values.toolResearch | default dict -}}
{{- $tools := $t.tools | default list -}}
{{- $names := fromJson (include "rosetta.toolNames" .) -}}
{{- $listed := fromJson (include "rosetta.toolsBySource" .) -}}
{{- if hasKey $listed "" -}}
{{- fail (printf "toolResearch.tools must be a subset of %s (ADR-0017 D3); tool names are not shown. Remove the name (TOOL_RESEARCH_TOOLS in airgap.env)" $names.all) -}}
{{- end -}}
{{- if and $tools (not $t.enabled) -}}
{{- fail "toolResearch.tools is set while toolResearch.enabled=false: a tool switch needs the mode switch (ADR-0017 D10). Set TOOL_RESEARCH_ENABLED=true in airgap.env, or clear TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- if and $listed.zos (not (include "rosetta.zosReadEnabled" .)) -}}
{{- fail (printf "toolResearch.tools names %s without zosRead.enabled=true: the tools' render guards are the z/OS read's (ADR-0017 D4, D10; ADR-0012 D3). Turn z/OS reads on (ZOS_READ_ENABLED=true in airgap.env), or remove %s from TOOL_RESEARCH_TOOLS" $names.or.zos $names.and.zos) -}}
{{- end -}}
{{- /* The agent offers the operator's whole list when the bridge registers every z/OS tool on it,
     else nothing (D3, answer_tools.start_catalogue), and with nothing to offer it refuses every
     turn; so every listed z/OS tool must be among the bridge's tools. */ -}}
{{- $registered := (.Values.zosRead | default dict).enabledTools | default list -}}
{{- range $listed.zos -}}
{{- if not (has . $registered) -}}
{{- fail (printf "toolResearch.tools names %s that zosRead.enabledTools does not name: the agent offers the whole list only when the bridge registers every z/OS tool on it, else no tool, and refuses every tool-research turn (ADR-0017 D3); tool names are not shown. Add the tool to zosRead.enabledTools (ZOS_READ_ENABLED_TOOLS in airgap.env), or remove it from TOOL_RESEARCH_TOOLS" $names.or.zos) -}}
{{- end -}}
{{- end -}}
{{- if and $t.enabled $tools -}}
{{- $z := .Values.zosRead | default dict -}}
{{- $zosAudit := $z.auditKey | default dict -}}
{{- $pipe := toString (($t.pipeSecret | default dict).secretName | default "") -}}
{{- $audit := $t.auditKey | default dict -}}
{{- $auditName := toString ($audit.secretName | default "") -}}
{{- if not $pipe -}}
{{- fail "toolResearch.tools lists a tool without toolResearch.pipeSecret.secretName: the agent answers a tool-research request only with the entry's own Pipe-held secret (ADR-0017 D4). Create the Secret (key pipe-secret) and set it (TOOL_RESEARCH_PIPE_SECRET in airgap.env), or clear TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- if has $pipe (compact (list $auditName (toString ($z.secretName | default "")) (toString (($z.bridgeToken | default dict).secretName | default "")) (toString (($z.pipeSecret | default dict).secretName | default "")) (toString ($zosAudit.secretName | default "")))) -}}
{{- fail "toolResearch.pipeSecret.secretName must differ from every zosRead Secret and from toolResearch.auditKey.secretName: the entry's secret has its own Secret, rotation and readers" -}}
{{- end -}}
{{- if include "rosetta.zosReadEnabled" . -}}
{{- if and $auditName (or (ne $auditName (toString ($zosAudit.secretName | default ""))) (ne (toString ($audit.key | default "")) (toString ($zosAudit.key | default "")))) -}}
{{- fail "toolResearch.auditKey must be empty or name the Secret and key of zosRead.auditKey while zosRead.enabled=true: a user has one audit tag on every audit line (ADR-0017 D4). Clear TOOL_RESEARCH_AUDIT_SECRET, or set it and TOOL_RESEARCH_AUDIT_SECRET_KEY to the z/OS read's" -}}
{{- end -}}
{{- else if .Values.openwebui.enabled -}}
{{- if not $auditName -}}
{{- fail "toolResearch.tools lists a tool without toolResearch.auditKey.secretName while zosRead.enabled=false: the docs Pipe tags every tool-research call with a keyed audit tag (ADR-0017 D4) and makes no such call without its key. Create the Secret and set it (TOOL_RESEARCH_AUDIT_SECRET in airgap.env), or clear TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- if not $audit.key -}}
{{- fail "toolResearch.auditKey.key must not be empty" -}}
{{- end -}}
{{- end -}}
{{- if $listed.splunk -}}
{{- include "rosetta.toolResearchSplunkGuards" . -}}
{{- end -}}
{{- if and (has "splunk_explore" $tools) (not (has "splunk_search" $tools)) -}}
{{- fail "toolResearch.tools names splunk_explore without splunk_search: the general search is offered beside the fixed ones, whose checks it shares. Add splunk_search to TOOL_RESEARCH_TOOLS, or remove splunk_explore from it" -}}
{{- end -}}
{{- if and (has "splunk_explore" $tools) (not (kindIs "map" (get (fromJson (toString .Values.teamTools.splunk.config)).backend "catalogue"))) -}}
{{- fail "toolResearch.tools names splunk_explore without a catalogue: the general search may read only what backend.catalogue of teamTools.splunk.config names. Write one (docs/team-tools.md#splunk-explore), or remove splunk_explore from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- if $listed.gitlab -}}
{{- include "rosetta.toolResearchGitlabGuards" . -}}
{{- end -}}
{{- end -}}
{{- if $t.enabled -}}
true
{{- end -}}
{{- end -}}

{{/*
splunk_search's render guards (ADR-0017 D4), the mapper's in model_config.tool_research_config
in the same order; messages name keys and rules, never values (the SMF names are site facts).
The agent is the Splunk gateway's second caller: the gateway is deployed, the agent has a
bearer Secret of its own (never Open WebUI's, the mode's or a z/OS read's), the gateway's
fixed SMF templates have their site names (no default) on indexes the gateway may search
(it refuses to start otherwise). Who may use the tool is SPLUNK_TOOL_GROUPS, which the
gateway's own guard requires (rosetta.toolGroups). Renders nothing.
*/}}
{{- define "rosetta.toolResearchSplunkGuards" -}}
{{- $t := .Values.toolResearch | default dict -}}
{{- $s := $t.splunk | default dict -}}
{{- $team := (.Values.teamTools | default dict).splunk | default dict -}}
{{- $z := .Values.zosRead | default dict -}}
{{- if not (include "rosetta.splunkGatewayEnabled" .) -}}
{{- fail "toolResearch.tools names splunk_search without teamTools.splunk.enabled=true: the tool reads through the Splunk gateway, as its second caller (ADR-0017 D4; ADR-0015). Deploy the gateway (SPLUNK_GATEWAY_ENABLED=true in airgap.env), or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- /* ADR-0017 D4: the caller paths of ADR-0012 D3 guard (c) are closed for this tool too. */ -}}
{{- $paths := "the agent's callers are limited to this namespace while it can search Splunk (ADR-0017 D4; ADR-0012 D3 guard (c)); change it, or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- if not .Values.networkPolicy.enabled -}}
{{- fail (printf "toolResearch.tools names splunk_search with networkPolicy.enabled=false (AGENT_NETWORK_POLICY): %s" $paths) -}}
{{- end -}}
{{- if .Values.networkPolicy.allowedNamespaces -}}
{{- fail (printf "toolResearch.tools names splunk_search with networkPolicy.allowedNamespaces set (AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES): %s" $paths) -}}
{{- end -}}
{{- $secret := toString ($s.secretName | default "") -}}
{{- if not $secret -}}
{{- fail "toolResearch.tools names splunk_search without toolResearch.splunk.secretName: the agent calls the Splunk gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 D4). Create the Secret (key agent-secret) and set it (TOOL_RESEARCH_SPLUNK_SECRET in airgap.env), or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- $others := list (toString ($team.secretName | default "")) (toString (($t.pipeSecret | default dict).secretName | default "")) (toString (($t.auditKey | default dict).secretName | default "")) (toString ($z.secretName | default "")) (toString (($z.bridgeToken | default dict).secretName | default "")) (toString (($z.pipeSecret | default dict).secretName | default "")) (toString (($z.auditKey | default dict).secretName | default "")) -}}
{{- if has $secret (compact $others) -}}
{{- fail "toolResearch.splunk.secretName must differ from teamTools.splunk.secretName, toolResearch.pipeSecret.secretName, toolResearch.auditKey.secretName and every zosRead Secret: the agent's gateway secret has its own Secret, rotation and readers" -}}
{{- end -}}
{{- $smf := $s.smf | default dict -}}
{{- /* The gateway check above parsed the configuration; its backend is an object there. */ -}}
{{- $backend := (fromJson (toString $team.config)).backend | default dict -}}
{{- $own := false -}}
{{- range $backend.templates | default list -}}
{{- if and (kindIs "map" .) (eq (toString .offer_to_agent) "true") }}{{ $own = true }}{{ end -}}
{{- end -}}
{{- if not (or $smf $own) -}}
{{- fail "toolResearch.tools names splunk_search with nothing to search with: set a block in toolResearch.splunk.smf (TOOL_RESEARCH_SPLUNK_SMF30, TOOL_RESEARCH_SPLUNK_SMF14_15 or TOOL_RESEARCH_SPLUNK_SMF62_64 in airgap.env; the gateway's SMF templates have no default site names, ADR-0017 D3), or mark a template of your own with offer_to_agent in teamTools.splunk.config, or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- $common := list "index" "sourcetype" "retention_days" "job" -}}
{{- /* What each source may add (gateways/smf_templates.json owns the patterns): name to pattern, "" for a field name. */ -}}
{{- $may := dict "smf30" (dict "subtype_value" "[A-Za-z0-9_.:-]{1,64}" "good_code" "0{1,8}" "job_number" "") "smf14_15" (dict "system" "") "smf62_64" (dict "system" "" "opened" "" "opened_value" "[A-Za-z0-9_.:-]{1,64}") -}}
{{- $also := dict "smf30" "subtype_value, good_code, job_number" "smf14_15" "system" "smf62_64" "system, opened, opened_value" -}}
{{- $wanted := dict "smf30" (concat $common (list "step" "procstep" "program" "completion" "abend" "subtype")) "smf14_15" (concat $common (list "dataset" "record_type")) "smf62_64" (concat $common (list "dataset" "record_type")) -}}
{{- $allowed := $backend.allowed_indexes | default list -}}
{{- range $source, $block := $smf -}}
{{- $want := index $wanted $source -}}
{{- $key := printf "TOOL_RESEARCH_SPLUNK_%s" (upper $source) -}}
{{- $optional := index $may $source -}}
{{- $named := list -}}
{{- if kindIs "map" $block -}}
{{- range keys $block }}{{ if not (hasKey $optional .) }}{{ $named = append $named . }}{{ end }}{{ end -}}
{{- end -}}
{{- $exact := and (kindIs "map" $block) (eq (len $named) (len $want)) -}}
{{- range $want -}}
{{- if not (and (kindIs "map" $block) (hasKey $block .)) }}{{ $exact = false }}{{ end -}}
{{- end -}}
{{- if not $exact -}}
{{- fail (printf "toolResearch.splunk.smf.%s must have exactly the keys %s%s (ADR-0017 D3); names and values are not shown (%s in airgap.env)" $source (join ", " $want) (printf ", and optionally %s" (index $also $source)) $key) -}}
{{- end -}}
{{- range $name, $value := $block -}}
{{- $text := toString $value -}}
{{- /* The shape only: the reserved names are the gateway's data file's (gateways/smf_templates.json),
     checked by validate and the deploy mapper with the gateway's own rule. */ -}}
{{- $rule := "a field name: a letter, then up to 63 of A-Z, a-z, 0-9, '_' or single dots between them" -}}
{{- $fits := and (kindIs "string" $value) (le (len $text) 64) (regexMatch "^[A-Za-z][A-Za-z0-9_]*([.][A-Za-z0-9_]+)*$" $text) -}}
{{- if eq $name "index" -}}
{{- $rule = "1 to 80 of A-Z, a-z, 0-9, '_' or '-', not starting with '-'" -}}
{{- $fits = and (kindIs "string" $value) (regexMatch "^[A-Za-z0-9_][A-Za-z0-9_-]{0,79}$" $text) -}}
{{- else if eq $name "sourcetype" -}}
{{- $rule = "1 to 128 of A-Z, a-z, 0-9, '_', '.', ':' or '-'" -}}
{{- $fits = and (kindIs "string" $value) (regexMatch "^[A-Za-z0-9_.:-]{1,128}$" $text) -}}
{{- else if eq $name "retention_days" -}}
{{- $rule = "an integer from 1 to 366" -}}
{{- $fits = and (not (kindIs "string" $value)) (regexMatch "^[0-9]{1,3}$" $text) -}}
{{- if $fits }}{{ $fits = and (ge (int $value) 1) (le (int $value) 366) }}{{ end -}}
{{- else if get $optional $name -}}
{{- $rule = printf "text matching %s" (get $optional $name) -}}
{{- $fits = and (kindIs "string" $value) (regexMatch (printf "^(?:%s)$" (get $optional $name)) $text) -}}
{{- end -}}
{{- if not $fits -}}
{{- fail (printf "toolResearch.splunk.smf.%s.%s must be %s; the value is not shown (%s in airgap.env)" $source $name $rule $key) -}}
{{- end -}}
{{- end -}}
{{- if not (has (toString $block.index) $allowed) -}}
{{- fail (printf "toolResearch.splunk.smf.%s.index must be listed in backend.allowed_indexes of teamTools.splunk.config: the gateway refuses to start otherwise (ADR-0015 D2); the value is not shown (%s in airgap.env)" $source $key) -}}
{{- end -}}
{{- end -}}
{{- /* ADR-0017 D6 and D10 step 5: no Splunk tool is offered before the paced check and an
     approved operation deadline. The operation deadline is the agent's TOOL_RESEARCH_DEADLINE_S
     tunable when set, else requestDeadlineSeconds; it must exceed 300 s (and lie below
     route.timeoutSeconds: rosetta.toolResearchPaced). */ -}}
{{- $own := float64 (dig "agent" "TOOL_RESEARCH_DEADLINE_S" 0 (.Values.tunables | default dict)) -}}
{{- $operation := ternary $own (float64 (.Values.requestDeadlineSeconds | default 0)) (gt $own 0.0) -}}
{{- if not (and (eq ($s.pacedCheck | toString) "true") (gt $operation 300.0)) -}}
{{- fail "toolResearch.tools names splunk_search before ADR-0017 D6's precondition holds: a Splunk search needs an answer that may take longer than 300 s (D10 step 5). It needs toolResearch.splunk.pacedCheck=true (LONG_ANSWER_CHECK_PASSED, set once sh scripts/airgap/long_answer_check.sh has passed) and an operation deadline above 300 s and below route.timeoutSeconds: set route.timeoutSeconds (ROUTE_TIMEOUT_S) to 302 or more and tunables.agent.TOOL_RESEARCH_DEADLINE_S above 300 and below it, or remove splunk_search from TOOL_RESEARCH_TOOLS" -}}
{{- end -}}
{{- end -}}

{{/*
Whether the paced check is recorded (ADR-0017 D6), with the mode on or off: the agent gets the
record. Without it the mode deadline (tunables.agent.TOOL_RESEARCH_DEADLINE_S) keeps ADR-0017 D6's
interim bound (at most 299; the schema's range is the lifted one); with it the operation deadline
(that key, else requestDeadlineSeconds) lies below route.timeoutSeconds (decided 2026-12-10). The
mapper holds the same bounds (tunables.py, route_timeout).
*/}}
{{- define "rosetta.toolResearchPaced" -}}
{{- $own := float64 (dig "agent" "TOOL_RESEARCH_DEADLINE_S" 0 (.Values.tunables | default dict)) -}}
{{- if ne (((.Values.toolResearch | default dict).splunk | default dict).pacedCheck | toString) "true" -}}
{{- if gt $own 299.0 -}}
{{- fail "tunables.agent.TOOL_RESEARCH_DEADLINE_S must be a number from 1 to 299 without toolResearch.splunk.pacedCheck=true: ADR-0017 D6's interim bound, which LONG_ANSWER_CHECK_PASSED=true (once sh scripts/airgap/long_answer_check.sh has passed) lifts to below route.timeoutSeconds" -}}
{{- end -}}
{{- else -}}
{{- $operation := ternary $own (float64 (.Values.requestDeadlineSeconds | default 0)) (gt $own 0.0) -}}
{{- if ge $operation (float64 .Values.route.timeoutSeconds) -}}
{{- fail "the operation deadline (tunables.agent.TOOL_RESEARCH_DEADLINE_S, else requestDeadlineSeconds) must be below route.timeoutSeconds while toolResearch.splunk.pacedCheck=true: a tool-research turn's deadline must end before the route cut (ADR-0017 D6). Lower TOOL_RESEARCH_DEADLINE_S or REQUEST_DEADLINE_S, or raise ROUTE_TIMEOUT_S" -}}
{{- end -}}
true
{{- end -}}
{{- end -}}

{{/*
The GitLab reads' render guards (ADR-0017 D4), the mapper's in
model_config.tool_research_config in the same order; messages name keys, never values. The
agent is the GitLab gateway's second caller (ADR-0014 D4 as amended): the gateway is deployed,
the agent's callers are closed to this namespace, the agent has a bearer Secret of its own
(never Open WebUI's, the Splunk tool's, the mode's or a z/OS read's) and sign-in roles are listed.
Who may use the tools is GITLAB_TOOL_GROUPS, which the gateway's own guard requires
(rosetta.toolGroups). Renders nothing.
*/}}
{{- define "rosetta.toolResearchGitlabGuards" -}}
{{- $t := .Values.toolResearch | default dict -}}
{{- $team := (.Values.teamTools | default dict).gitlab | default dict -}}
{{- $z := .Values.zosRead | default dict -}}
{{- $names := fromJson (include "rosetta.toolNames" .) -}}
{{- $named := printf "toolResearch.tools names %s" $names.or.gitlab -}}
{{- $remove := printf "or remove %s from TOOL_RESEARCH_TOOLS" $names.and.gitlab -}}
{{- if not (include "rosetta.gitlabGatewayEnabled" .) -}}
{{- fail (printf "%s without teamTools.gitlab.enabled=true: the tools read through the GitLab gateway, as its second caller (ADR-0017 D4; ADR-0014). Deploy the gateway (GITLAB_GATEWAY_ENABLED=true in airgap.env), %s" $named $remove) -}}
{{- end -}}
{{- $paths := printf "the agent's callers are limited to this namespace while it can read GitLab (ADR-0017 D4; ADR-0012 D3 guard (c)); change it, %s" $remove -}}
{{- if not .Values.networkPolicy.enabled -}}
{{- fail (printf "%s with networkPolicy.enabled=false (AGENT_NETWORK_POLICY): %s" $named $paths) -}}
{{- end -}}
{{- if .Values.networkPolicy.allowedNamespaces -}}
{{- fail (printf "%s with networkPolicy.allowedNamespaces set (AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES): %s" $named $paths) -}}
{{- end -}}
{{- $secret := toString (($t.gitlab | default dict).secretName | default "") -}}
{{- if not $secret -}}
{{- fail (printf "%s without toolResearch.gitlab.secretName: the agent calls the GitLab gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 D4). Create the Secret (key agent-secret) and set it (TOOL_RESEARCH_GITLAB_SECRET in airgap.env), %s" $named $remove) -}}
{{- end -}}
{{- $others := list (toString ($team.secretName | default "")) (toString (($t.splunk | default dict).secretName | default "")) (toString (($t.pipeSecret | default dict).secretName | default "")) (toString (($t.auditKey | default dict).secretName | default "")) (toString ($z.secretName | default "")) (toString (($z.bridgeToken | default dict).secretName | default "")) (toString (($z.pipeSecret | default dict).secretName | default "")) (toString (($z.auditKey | default dict).secretName | default "")) -}}
{{- if has $secret (compact $others) -}}
{{- fail "toolResearch.gitlab.secretName must differ from teamTools.gitlab.secretName, toolResearch.splunk.secretName, toolResearch.pipeSecret.secretName, toolResearch.auditKey.secretName and every zosRead Secret: the agent's gateway secret has its own Secret, rotation and readers" -}}
{{- end -}}
{{- $oidc := .Values.openwebui.oidc | default dict -}}
{{- /* Open WebUI's own guard and the schema already refuse an empty or blank list while it is on. */ -}}
{{- if not ($oidc.allowedRoles | default "" | trim) -}}
{{- fail (printf "%s without openwebui.oidc.allowedRoles: no listed sign-in role establishes who reaches the tools (ADR-0017 D4; ADR-0014 D4 guard (b)). Set the sign-in roles (OPENWEBUI_OIDC_ALLOWED_ROLES in airgap.env), %s" $named $remove) -}}
{{- end -}}
{{- end -}}

{{/* Whether the agent reads GitLab: the mode is on (its guards passed) and a tool of GitLab is listed. */}}
{{- define "rosetta.toolResearchGitlab" -}}
{{- if and (include "rosetta.toolResearchEnabled" .) (fromJson (include "rosetta.toolsBySource" .)).gitlab -}}
true
{{- end -}}
{{- end -}}

{{/* Whether the agent searches Splunk: the mode is on (its guards passed) and a tool of Splunk is listed. */}}
{{- define "rosetta.toolResearchSplunk" -}}
{{- if and (include "rosetta.toolResearchEnabled" .) (fromJson (include "rosetta.toolsBySource" .)).splunk -}}
true
{{- end -}}
{{- end -}}

{{/* The Open WebUI side of the tool-research switch (ADR-0017 D10): the docs Pipe proves its
     calls only while the agent can run the mode: the mode on and a tool listed. A listed z/OS
     tool the bridge does not register, which would leave the agent nothing to offer (D3), is
     refused by toolResearchEnabled before this; the manuals search is the agent's own
     retrieval and needs no registration. */}}
{{- define "rosetta.toolResearchEntry" -}}
{{- $tools := (.Values.toolResearch).tools | default list -}}
{{- if and .Values.openwebui.enabled (include "rosetta.toolResearchEnabled" .) (not (empty $tools)) -}}
true
{{- end -}}
{{- end -}}

{{/* The caller's model key (docs/agent.md#caller-model-keys): "true" while the site tunable
     CALLER_MODEL_KEYS_ENABLED is on and Open WebUI, where users enter a key, is deployed. Everything
     it renders follows from this. Without Open WebUI the agent alone reads the switch and refuses. */}}
{{- define "rosetta.callerModelKeys" -}}
{{- $agent := (.Values.tunables | default dict).agent | default dict -}}
{{- if include "rosetta.openwebuiEnabled" . -}}
{{- $on := eq (toString (get $agent "CALLER_MODEL_KEYS_ENABLED")) "true" -}}
{{- if and (get $agent "DEPARTMENT_KEY_GROUPS") (not $on) -}}
{{- fail "DEPARTMENT_KEY_GROUPS needs CALLER_MODEL_KEYS_ENABLED=true" -}}
{{- end -}}
{{- if and (get $agent "DEPARTMENT_KEY_GROUPS") (not (.Values.groupStatement | default dict).secretName) -}}
{{- fail "DEPARTMENT_KEY_GROUPS needs groupStatement.secretName: the agent takes a user's groups only when Open WebUI signs them" -}}
{{- end -}}
{{- if $on -}}true{{- end -}}
{{- end -}}
{{- end -}}

{{/* "true" while a department key can be used: the agent then mounts Secret rag-department-keys. */}}
{{- define "rosetta.departmentKeys" -}}
{{- if and (include "rosetta.callerModelKeys" .) (dig "agent" "DEPARTMENT_KEY_GROUPS" "" (.Values.tunables | default dict)) -}}
true
{{- end -}}
{{- end -}}
