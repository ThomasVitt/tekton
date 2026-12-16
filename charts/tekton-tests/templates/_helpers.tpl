{{- define "tekton-tests.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}

{{/* Namen aller Test-Pipelines aus files/tests, ohne nightly.exclude */}}
{{- define "tekton-tests.testPipelines" -}}
{{- $names := list }}
{{- range $path, $_ := .Files.Glob "files/tests/*.yaml" }}
{{- $name := (fromYaml ($.Files.Get $path)).metadata.name }}
{{- if not (has $name $.Values.nightly.exclude) }}
{{- $names = append $names $name }}
{{- end }}
{{- end }}
{{- toJson $names }}
{{- end }}
