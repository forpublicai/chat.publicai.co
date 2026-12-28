{{/*
Derive the sorted list of upstream provider secret keys required by the active
models (models/ YAML files) and pass-through endpoints (passthrough/ YAML files)
for the current environment (.Values.global.environment).

Any `os.environ/<KEY>` reference in an active model or pass-through file is
automatically included, plus any explicit escape-hatch entries in
`secrets.extraProviderApiKeys`. Per-key rendering options (e.g. `defaultEmpty`)
are read from `secrets.providerKeyOptions.<KEY>`.

Returns a YAML mapping `{ keys: [ { name: <KEY>, defaultEmpty: <bool> }, ... ] }`
so callers can consume it safely via `(include "litellm.providerApiKeys" . | fromYaml).keys`
even when the list is empty.
*/}}
{{- define "litellm.providerApiKeys" -}}
{{- $env := "" -}}
{{- if and .Values.global (hasKey .Values.global "environment") -}}
  {{- $env = .Values.global.environment -}}
{{- end -}}
{{- $infraKeys := list "DB_PASSWORD" "DB_HOST" "DATABASE_URL" "REDIS_URL" "REDIS_HOST" "LITELLM_MASTER_KEY" "LITELLM_SALT_KEY" "LAGO_API_KEY" "HF_CURRENT_AI_CREDITS" "SLACK_WEBHOOK_URL" "PAI_STAGING_ROUTER_API_KEY" -}}
{{- $keySet := dict -}}
{{- $options := dict -}}
{{- if and .Values.secrets (hasKey .Values.secrets "providerKeyOptions") .Values.secrets.providerKeyOptions -}}
  {{- $options = .Values.secrets.providerKeyOptions -}}
{{- end -}}
{{- range $path, $_ := .Files.Glob "models/**/*.yaml" -}}
  {{- $data := $.Files.Get $path | fromYaml -}}
  {{- $shouldRender := true -}}
  {{- if and $data $data.environments -}}
    {{- if not (has $env $data.environments) -}}
      {{- $shouldRender = false -}}
    {{- end -}}
  {{- end -}}
  {{- if and $shouldRender $data $data.models -}}
    {{- $modelsYaml := toYaml $data.models -}}
    {{- range (regexFindAll "os\\.environ/[A-Za-z0-9_]+" $modelsYaml -1) -}}
      {{- $key := trimPrefix "os.environ/" . -}}
      {{- if not (has $key $infraKeys) -}}
        {{- $_ := set $keySet $key true -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- range $path, $_ := .Files.Glob "passthrough/**/*.yaml" -}}
  {{- $data := $.Files.Get $path | fromYaml -}}
  {{- $shouldRender := true -}}
  {{- if and $data $data.environments -}}
    {{- if not (has $env $data.environments) -}}
      {{- $shouldRender = false -}}
    {{- end -}}
  {{- end -}}
  {{- if and $shouldRender $data $data.pass_through_endpoints -}}
    {{- $ptYaml := toYaml $data.pass_through_endpoints -}}
    {{- range (regexFindAll "os\\.environ/[A-Za-z0-9_]+" $ptYaml -1) -}}
      {{- $key := trimPrefix "os.environ/" . -}}
      {{- if not (has $key $infraKeys) -}}
        {{- $_ := set $keySet $key true -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- $extraOpts := dict -}}
{{- if and .Values.secrets (hasKey .Values.secrets "extraProviderApiKeys") .Values.secrets.extraProviderApiKeys -}}
  {{- range .Values.secrets.extraProviderApiKeys -}}
    {{- if kindIs "map" . -}}
      {{- if and .name (not (has .name $infraKeys)) -}}
        {{- $_ := set $keySet .name true -}}
        {{- if .defaultEmpty -}}
          {{- $_ := set $extraOpts .name (dict "defaultEmpty" true) -}}
        {{- end -}}
      {{- end -}}
    {{- else if and (kindIs "string" .) (not (has . $infraKeys)) -}}
      {{- $_ := set $keySet . true -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- $sortedNames := keys $keySet | sortAlpha -}}
{{- $result := list -}}
{{- range $name := $sortedNames -}}
  {{- $defaultEmpty := false -}}
  {{- if hasKey $options $name -}}
    {{- $opt := index $options $name -}}
    {{- if and (kindIs "map" $opt) $opt.defaultEmpty -}}
      {{- $defaultEmpty = true -}}
    {{- end -}}
  {{- end -}}
  {{- if hasKey $extraOpts $name -}}
    {{- $opt := index $extraOpts $name -}}
    {{- if and (kindIs "map" $opt) $opt.defaultEmpty -}}
      {{- $defaultEmpty = true -}}
    {{- end -}}
  {{- end -}}
  {{- $result = append $result (dict "name" $name "defaultEmpty" $defaultEmpty) -}}
{{- end -}}
{{- toYaml (dict "keys" $result) -}}
{{- end -}}
