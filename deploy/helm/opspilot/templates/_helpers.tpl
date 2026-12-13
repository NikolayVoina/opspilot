{{- define "opspilot.image" -}}
{{- if .Values.image -}}
{{ .Values.image }}
{{- else -}}
{{ required "set image, or imageRepository and imageDigest" .Values.imageRepository }}@{{ required "no version has been promoted yet: imageDigest is empty" .Values.imageDigest }}
{{- end -}}
{{- end }}

{{- /* The LiteLLM config: a file copied into the chart when it is packaged, or a value (Argo CD) */ -}}
{{- define "opspilot.litellmConfig" -}}
{{ .Values.litellmConfig | default (.Files.Get "files/litellm.yaml") | required "copy litellm/config.yaml to files/litellm.yaml, or pass it as litellmConfig" }}
{{- end }}

{{- define "opspilot.podSecurity" -}}
automountServiceAccountToken: false
{{ include "opspilot.podSecurityWithToken" . }}
{{- end }}

{{- /* For the one pod that talks to the Kubernetes API */ -}}
{{- define "opspilot.podSecurityWithToken" -}}
enableServiceLinks: false
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  fsGroup: 10001
  seccompProfile: { type: RuntimeDefault }
{{- end }}

{{- /* The container cannot change its own disk; what it must write goes to a mounted volume. */ -}}
{{- define "opspilot.containerSecurity" -}}
securityContext:
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities: { drop: [ALL] }
{{- end }}

{{- /* For the model servers, which have not been run with a read-only disk yet. */ -}}
{{- define "opspilot.containerSecurityWritable" -}}
securityContext:
  allowPrivilegeEscalation: false
  capabilities: { drop: [ALL] }
{{- end }}

{{- /*
Three probes for a web server. startup: wait this long for the first answer, and only then let
the other two begin. readiness: send it requests or not. liveness: restart it when it hangs.
*/ -}}
{{- define "opspilot.httpProbes" -}}
startupProbe: { httpGet: { path: {{ .path }}, port: {{ .port }} }, periodSeconds: 5, failureThreshold: {{ .startup | default 60 }} }
readinessProbe: { httpGet: { path: {{ .ready | default .path }}, port: {{ .port }} }, periodSeconds: 10 }
livenessProbe: { httpGet: { path: {{ .path }}, port: {{ .port }} }, periodSeconds: 20, timeoutSeconds: 5, failureThreshold: 3 }
{{- end }}

{{- define "opspilot.tcpProbes" -}}
startupProbe: { tcpSocket: { port: {{ .port }} }, periodSeconds: 5, failureThreshold: {{ .startup | default 60 }} }
readinessProbe: { tcpSocket: { port: {{ .port }} }, periodSeconds: 10 }
livenessProbe: { tcpSocket: { port: {{ .port }} }, periodSeconds: 20, failureThreshold: 3 }
{{- end }}

{{- define "opspilot.internalKey" -}}
valueFrom: { secretKeyRef: { name: internal-keys, key: {{ . }} } }
{{- end }}

{{- define "opspilot.keys" -}}
- name: LANGFUSE_HOST
  value: https://cloud.langfuse.com
# Every trace says where it came from and which build made it, so Langfuse can filter and compare.
- name: LANGFUSE_TRACING_ENVIRONMENT
  value: {{ .Values.environment }}
- name: LANGFUSE_RELEASE
  value: {{ .Chart.Version | quote }}
{{- range list "LANGFUSE_PUBLIC_KEY" "LANGFUSE_SECRET_KEY" }}
- name: {{ . }}
  valueFrom: { secretKeyRef: { name: opspilot, key: {{ . }} } }
{{- end }}
{{- end }}

{{- /* off, shadow or enforce; anything else stops the install with the reason. */ -}}
{{- define "opspilot.attackClassifierMode" -}}
{{- $mode := .Values.attackClassifier.mode | toString -}}
{{- if not (has $mode (list "off" "shadow" "enforce")) -}}
{{- fail (printf "attackClassifier.mode is %q: write \"off\", \"shadow\" or \"enforce\", in quotes" $mode) -}}
{{- end -}}
{{- $mode -}}
{{- end }}

{{- /*
An AWS identity for a pod (awsRoles): a token that Kubernetes signs for the pod's ServiceAccount,
with AWS STS as its audience, and the variables every AWS SDK reads to trade it for short-lived
keys of the role. The same thing the EKS pod identity webhook adds to a pod, written out here.
awsEnv takes the role ARN.
*/ -}}
{{- define "opspilot.awsEnv" -}}
- { name: AWS_ROLE_ARN, value: {{ . | quote }} }
- { name: AWS_WEB_IDENTITY_TOKEN_FILE, value: /var/run/secrets/aws/token }
- { name: AWS_STS_REGIONAL_ENDPOINTS, value: regional }
{{- end }}

{{- define "opspilot.awsTokenMount" -}}
- { name: aws-token, mountPath: /var/run/secrets/aws, readOnly: true }
{{- end }}

{{- /* An hour, renewed by the kubelet at 80% of that; the SDKs read the file again each time. */ -}}
{{- define "opspilot.awsTokenVolume" -}}
- name: aws-token
  projected:
    sources:
      - serviceAccountToken: { audience: sts.amazonaws.com, expirationSeconds: 3600, path: token }
{{- end }}

{{- /* LiteLLM's role, only while Bedrock is on: with Bedrock off it has no reason to call AWS. */ -}}
{{- define "opspilot.litellmRole" -}}
{{- if .Values.bedrock.enabled }}{{ .Values.awsRoles.litellm }}{{ end -}}
{{- end }}
