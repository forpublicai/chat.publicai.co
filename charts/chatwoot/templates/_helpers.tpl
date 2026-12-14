{{- define "chatwoot.namespace" -}}
{{- .Values.global.namespace | default .Release.Namespace -}}
{{- end -}}

{{- define "chatwoot.serviceAccountName" -}}
{{- .Values.serviceAccount.name | default "chatwoot-sa" -}}
{{- end -}}

{{- define "chatwoot.image" -}}
{{- printf "%s:%s" .Values.image.repository .Values.image.tag -}}
{{- end -}}
