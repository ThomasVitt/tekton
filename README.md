# Tekton Tasks mit nächtlicher Testsuite

Dieses Repo enthält Tekton Tasks, zu jedem Task eine Test-Pipeline und einen
nächtlichen Testlauf über Tekton Triggers. Es gibt keine eigenen Scripts
außerhalb der Task-Steps: alles ist ein Helm Chart, das ArgoCD in den
Namespace `tekton-tests` ausrollt.

```
charts/tekton-tests/
  Chart.yaml
  values.yaml        Konfiguration (Artifactory, Zeitplan, Workspace, ...)
  files/tasks/       Tekton Tasks (build-image, upload-image, delete-image)
  files/tests/       Eine Test-Pipeline pro Task
  templates/         Tasks, Tests und nächtlicher Lauf (TriggerTemplate, EventListener, CronJob, RBAC)
argocd/              ArgoCD Application (einmalig anlegen)
secret-example.yaml  Vorlage für die Artifactory-Zugangsdaten (nicht im Chart)
```

## Tasks

| Task | Was er tut | Wichtige Parameter |
|---|---|---|
| `build-image` | Baut mit Buildah ein Image auf Basis von `registry.access.redhat.com/ubi10/ubi` und legt es als OCI-Archiv im Workspace `source` ab | `IMAGE`, `CONTAINERFILE`, `BASE_IMAGE` |
| `upload-image` | Lädt das OCI-Archiv mit Skopeo in die Artifactory Docker Registry | `IMAGE` (z. B. `artifactory.example.com/docker-local/app:1.0`) |
| `delete-image` | Löscht einen Tag über die Artifactory REST API | `ARTIFACTORY_URL`, `REPOSITORY_KEY`, `IMAGE_NAME`, `TAG` |

`upload-image` und `delete-image` erwarten einen Workspace `credentials` mit
den Dateien `username` und `password` (Artifactory API-Token), z. B. aus dem
Secret `artifactory-credentials`.

Damit `BASE_IMAGE` wirkt, sollte das Containerfile so beginnen:

```dockerfile
ARG BASE_IMAGE=registry.access.redhat.com/ubi10/ubi:latest
FROM ${BASE_IMAGE}
```

## Tests

Jede Test-Pipeline bereitet ihre Testdaten selbst vor, ruft den Task auf und
prüft das Ergebnis in einem `assert`-Schritt. Ein fehlgeschlagener Assert lässt
den PipelineRun fehlschlagen.

| Test | Prüft |
|---|---|
| `test-build-image` | Build läuft nur auf UBI 10, Digest-Format stimmt, OCI-Archiv enthält das Test-Label |
| `test-upload-image` | Image ist danach in Artifactory mit demselben Digest abrufbar; räumt im `finally` auf |
| `test-delete-image` | Nach dem Löschen ist das Image nicht mehr abrufbar |

Test-Images landen in Artifactory unter `<REPOSITORY>/tekton-tests/...` mit
dem PipelineRun-Namen als Tag und werden am Ende wieder gelöscht.

## Nächtlicher Lauf

```
CronJob (02:00) --POST--> EventListener nightly-tests
                            └─ TriggerTemplate nightly-tests   -> je Test-Pipeline ein PipelineRun
```

- `templates/nightly-trigger.yaml`: Das **TriggerTemplate** wird von Helm aus
  allen Dateien in `files/tests/` erzeugt und legt pro Test-Pipeline einen
  PipelineRun an (eigenes PVC als Workspace `shared`, Secret als Workspace
  `credentials`). Alle Runs einer Nacht tragen das Label
  `tekton-tests/trigger=<uid>`. Einzelne Tests lassen sich über
  `nightly.exclude` in `values.yaml` ausnehmen.
- `templates/nightly-cronjob.yaml`: Kubernetes hat keinen Zeitplan für Tekton Triggers,
  deshalb schickt ein **CronJob** zum Zeitpunkt aus `nightly.schedule` (Standard 02:00 Uhr Europe/Berlin) nur ein leeres
  Event per `curl` an den EventListener.
- **Aufräumen** übernimmt der Pruner von OpenShift Pipelines: Die
  Namespace-Annotationen in `argocd/application.yaml` löschen PipelineRuns und
  TaskRuns, die älter als 7 Tage sind.

Manuell starten:

```bash
oc create job -n tekton-tests --from=cronjob/nightly-tests manual-$(date +%s)
```

Ergebnis ansehen: in der OpenShift-Konsole unter Pipelines → PipelineRuns
(Namespace `tekton-tests`) oder

```bash
oc get pipelinerun -n tekton-tests -l tekton-tests/suite=nightly
```

## Einrichtung

1. **Konfiguration anpassen:** In `charts/tekton-tests/values.yaml` unter
   `artifactory` Registry-Host, Repository-Key und Artifactory-URL eintragen.
2. **Secret anlegen** (nicht im Klartext ins Repo), siehe `secret-example.yaml`:

   ```bash
   oc create secret generic artifactory-credentials -n tekton-tests \
     --from-literal=username=<user> --from-literal=password=<api-token>
   ```

   Alternativ als SealedSecret unter `charts/tekton-tests/templates/` ablegen.
3. **ArgoCD Application anlegen:**

   ```bash
   oc apply -f argocd/application.yaml
   ```

   Die Application synchronisiert Tasks, Test-Pipelines und den Nachtlauf nach
   `tekton-tests` und legt den Namespace bei Bedarf an.

Voraussetzungen: OpenShift Pipelines (stellt den ServiceAccount `pipeline` mit
der nötigen SCC für Buildah bereit, inkl. Tekton Triggers und Pruner) und
OpenShift GitOps. Die ArgoCD-Instanz braucht das Recht, eine
ClusterRoleBinding anzulegen (für den EventListener).

## Einen neuen Task hinzufügen

1. `charts/tekton-tests/files/tasks/<name>.yaml` anlegen.
2. `charts/tekton-tests/files/tests/test-<name>.yaml` anlegen. Die Test-Pipeline braucht
   - die Parameter `registry`, `repository`, `artifactory-url`
     (auch wenn sie nicht genutzt werden),
   - die Workspaces `shared` und `credentials`.
3. Committen. Mehr ist nicht nötig: Helm übernimmt alle Dateien aus `files/`
   und nimmt jede Test-Pipeline automatisch in den Nachtlauf auf.

Die Dateien in `files/` werden **nicht** von Helm ausgewertet. Go-Templates wie
`skopeo inspect --format '{{.Digest}}'` in den Steps funktionieren deshalb ohne
Escaping.

## Lokal prüfen

```bash
helm lint charts/tekton-tests
helm template tekton-tests charts/tekton-tests -n tekton-tests
```

Ohne Release-Namen und `-n` setzt `helm template` den Platzhalter
`release-name` und den Namespace aus dem aktuellen kube-Kontext ein.

## Troubleshooting

### Von welchen Pipelines wird ein Task referenziert?

**Im Repo** (YAML-Dateien, inkl. `finally`):

```bash
T=delete-image; yq ea "select(.kind == \"Pipeline\") | select([.spec.tasks[], .spec.finally[]] | map(.taskRef.name) | contains([\"$T\"])) | .metadata.name" charts/tekton-tests/files/tests/*.yaml
```

**Im Cluster** (deployte Pipelines, auch Referenzen über den Cluster-Resolver):

```bash
oc get pipelines -A -o json | jq -r --arg t build-image '.items[] | select([.spec.tasks[]?, .spec.finally[]?] | any(.taskRef.name == $t or ((.taskRef.params // []) | any(.name == "name" and .value == $t)))) | "\(.metadata.namespace)/\(.metadata.name)"'
```

**Tatsächlich gelaufen** (über die Labels, die Tekton an jeden TaskRun hängt;
findet auch PipelineRuns mit eingebettetem `pipelineSpec`, aber nur solange der
Pruner die Runs noch nicht gelöscht hat):

```bash
oc get taskrun -A -l tekton.dev/task=build-image -o custom-columns='NS:.metadata.namespace,PIPELINE:.metadata.labels.tekton\.dev/pipeline' --no-headers | sort -u
```
