#!/usr/bin/env bash
# Startet für jede Test-Pipeline (Label tekton-tests/test=true) einen PipelineRun,
# wartet auf alle und gibt eine Zusammenfassung aus.
# Exit-Code 1, sobald ein Test fehlschlägt oder in den Timeout läuft.
set -euo pipefail

NAMESPACE="${NAMESPACE:?NAMESPACE muss gesetzt sein}"
REGISTRY="${REGISTRY:?REGISTRY muss gesetzt sein}"
REPOSITORY="${REPOSITORY:?REPOSITORY muss gesetzt sein}"
ARTIFACTORY_URL="${ARTIFACTORY_URL:?ARTIFACTORY_URL muss gesetzt sein}"
CREDENTIALS_SECRET="${CREDENTIALS_SECRET:-artifactory-credentials}"
PIPELINE_SA="${PIPELINE_SA:-pipeline}"
TEST_SELECTOR="${TEST_SELECTOR:-tekton-tests/test=true}"
WORKSPACE_SIZE="${WORKSPACE_SIZE:-1Gi}"
TEST_TIMEOUT="${TEST_TIMEOUT:-30m}"
WAIT_TIMEOUT_SECONDS="${WAIT_TIMEOUT_SECONDS:-3600}"
POLL_SECONDS="${POLL_SECONDS:-20}"

RUN_ID="$(date -u +%Y%m%d-%H%M%S)"

log() { echo "[$(date -u +%H:%M:%S)] $*"; }

log "Testlauf ${RUN_ID} in Namespace ${NAMESPACE}"

if ! oc get secret "${CREDENTIALS_SECRET}" -n "${NAMESPACE}" >/dev/null 2>&1; then
  log "FEHLER: Secret ${CREDENTIALS_SECRET} fehlt in ${NAMESPACE}"
  exit 1
fi

# Runs früherer Nächte aufräumen; der letzte Lauf bleibt bis zum nächsten Start sichtbar
oc delete pipelinerun -n "${NAMESPACE}" -l "tekton-tests/suite=nightly" --wait=false >/dev/null || true

read -r -a pipelines <<< "$(oc get pipelines -n "${NAMESPACE}" -l "${TEST_SELECTOR}" \
  -o jsonpath='{.items[*].metadata.name}')"

if [ "${#pipelines[@]}" -eq 0 ]; then
  log "FEHLER: keine Test-Pipelines mit Label ${TEST_SELECTOR} gefunden"
  exit 1
fi
log "Gefundene Tests (${#pipelines[@]}): ${pipelines[*]}"

declare -A runs=()
for p in "${pipelines[@]}"; do
  pr="$(oc create -n "${NAMESPACE}" -o jsonpath='{.metadata.name}' -f - <<EOF
apiVersion: tekton.dev/v1
kind: PipelineRun
metadata:
  generateName: ${p}-
  labels:
    tekton-tests/suite: nightly
    tekton-tests/run-id: "${RUN_ID}"
    tekton-tests/pipeline: ${p}
spec:
  pipelineRef:
    name: ${p}
  params:
    - name: registry
      value: "${REGISTRY}"
    - name: repository
      value: "${REPOSITORY}"
    - name: artifactory-url
      value: "${ARTIFACTORY_URL}"
  taskRunTemplate:
    serviceAccountName: ${PIPELINE_SA}
  timeouts:
    pipeline: ${TEST_TIMEOUT}
  workspaces:
    - name: shared
      volumeClaimTemplate:
        spec:
          accessModes: [ReadWriteOnce]
          resources:
            requests:
              storage: ${WORKSPACE_SIZE}
    - name: credentials
      secret:
        secretName: ${CREDENTIALS_SECRET}
EOF
)"
  runs["${p}"]="${pr}"
  log "Gestartet: ${p} -> ${pr}"
done

declare -A results=()
deadline=$(( $(date +%s) + WAIT_TIMEOUT_SECONDS ))
while :; do
  pending=0
  for p in "${pipelines[@]}"; do
    [ -n "${results[${p}]:-}" ] && continue
    status="$(oc get pipelinerun "${runs[${p}]}" -n "${NAMESPACE}" \
      -o jsonpath='{.status.conditions[?(@.type=="Succeeded")].status}' 2>/dev/null || true)"
    case "${status}" in
      True)  results["${p}"]="PASS"; log "PASS  ${p}" ;;
      False)
        reason="$(oc get pipelinerun "${runs[${p}]}" -n "${NAMESPACE}" \
          -o jsonpath='{.status.conditions[?(@.type=="Succeeded")].reason}' 2>/dev/null || true)"
        results["${p}"]="FAIL (${reason:-unbekannt})"; log "FAIL  ${p} (${reason})" ;;
      *) pending=$((pending + 1)) ;;
    esac
  done
  [ "${pending}" -eq 0 ] && break
  if [ "$(date +%s)" -ge "${deadline}" ]; then
    for p in "${pipelines[@]}"; do
      [ -z "${results[${p}]:-}" ] && results["${p}"]="TIMEOUT"
    done
    break
  fi
  sleep "${POLL_SECONDS}"
done

failed=0
echo
echo "================ Ergebnis Testlauf ${RUN_ID} ================"
for p in "${pipelines[@]}"; do
  printf '%-40s %-30s %s\n' "${p}" "${results[${p}]}" "${runs[${p}]}"
  [ "${results[${p}]}" = "PASS" ] || failed=$((failed + 1))
done
echo "=============================================================="
echo "${#pipelines[@]} Tests, $(( ${#pipelines[@]} - failed )) bestanden, ${failed} fehlgeschlagen"

if [ "${failed}" -gt 0 ]; then
  echo "Details: oc get pipelinerun -n ${NAMESPACE} -l tekton-tests/run-id=${RUN_ID}"
  exit 1
fi
