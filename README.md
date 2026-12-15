# Tekton Tasks mit nächtlicher Testsuite

Dieses Repo enthält Tekton Tasks, zu jedem Task eine Test-Pipeline und einen
nächtlichen Testlauf über Tekton Triggers. Es gibt keine eigenen Scripts
außerhalb der Task-Steps: alles ist deklarativ (Tekton, Kubernetes, ArgoCD)
und wird von ArgoCD in den Namespace `tekton-tests` synchronisiert.

```
tasks/            Tekton Tasks (build-image, upload-image, delete-image)
tests/            Eine Test-Pipeline pro Task (Label tekton-tests/test=true)
nightly/          Nächtlicher Lauf: TriggerTemplate, EventListener, CronJob, Konfiguration
argocd/           ArgoCD Application (einmalig anlegen)
kustomization.yaml  Einstiegspunkt für ArgoCD
secret-example.yaml Vorlage für die Artifactory-Zugangsdaten (nicht im Sync)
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
                            └─ TriggerBinding nightly-config   (Registry, Repo, URL, Secret)
                            └─ TriggerTemplate nightly-tests   -> je Test ein PipelineRun
```

- `nightly/trigger.yaml`: Das **TriggerTemplate** legt pro Test einen PipelineRun
  an (eigenes PVC als Workspace `shared`, Secret als Workspace `credentials`).
  Alle Runs einer Nacht tragen das Label `tekton-tests/trigger=<uid>`.
- `nightly/config.yaml`: Die **TriggerBinding** enthält die Konfiguration.
- `nightly/cronjob.yaml`: Kubernetes hat keinen Zeitplan für Tekton Triggers,
  deshalb schickt ein **CronJob** um 02:00 Uhr (Europe/Berlin) nur ein leeres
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

1. **Konfiguration anpassen:** In `nightly/config.yaml` Registry-Host,
   Repository-Key und Artifactory-URL eintragen.
2. **Secret anlegen** (nicht im Klartext ins Repo), siehe `secret-example.yaml`:

   ```bash
   oc create secret generic artifactory-credentials -n tekton-tests \
     --from-literal=username=<user> --from-literal=password=<api-token>
   ```

   Alternativ als SealedSecret ins Repo legen und in
   `nightly/kustomization.yaml` aufnehmen.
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

1. `tasks/<name>.yaml` anlegen und in `tasks/kustomization.yaml` eintragen.
2. `tests/test-<name>.yaml` anlegen und in `tests/kustomization.yaml` eintragen.
   Die Test-Pipeline braucht
   - die Parameter `registry`, `repository`, `artifactory-url`
     (auch wenn sie nicht genutzt werden),
   - die Workspaces `shared` und `credentials`.
3. In `nightly/trigger.yaml` einen PipelineRun-Eintrag ergänzen (6 Zeilen,
   der Rest kommt über die YAML-Anker des ersten Eintrags).
4. Committen. ArgoCD synchronisiert, der nächste Nachtlauf nimmt den Test mit.

## Lokal prüfen

```bash
kustomize build .
```
