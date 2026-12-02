#!/usr/bin/env bash
set -euo pipefail

repos=("${RELEASE_GHCR_REPO:?}")
digests=("${RELEASE_GHCR_DIGEST:?}")
if [[ -n "${RELEASE_DOCKERHUB_REPO:-}" ]]; then
  repos+=("$RELEASE_DOCKERHUB_REPO")
  digests+=("${RELEASE_DOCKERHUB_DIGEST:?}")
fi
tag=${RELEASE_TAG:?}
summary=${GITHUB_STEP_SUMMARY:-/dev/stdout}
previous=()
attempted=()

inspect_digest() {
  docker buildx imagetools inspect "$1" --format '{{json .Manifest.Digest}}' | tr -d '"'
}

promote() {
  local repo=$1 digest=$2 ref=$3
  docker buildx imagetools create -t "${repo}:${ref}" "${repo}@${digest}"
  [[ "$(inspect_digest "${repo}:${ref}")" == "$digest" ]]
}

recover_latest() {
  local rc=$?
  if (( rc == 0 )); then
    return
  fi
  set +e
  printf '\nDocker promotion failed for %s. Re-run the workflow for this tag to complete version tags.\n' "$tag" >> "$summary"
  local i repo current
  for i in "${attempted[@]}"; do
    repo=${repos[i]}
    if [[ -z "${previous[i]}" ]]; then
      printf 'First release at `%s`. No previous latest digest exists.\n' "$repo" >> "$summary"
      continue
    fi
    current=$(inspect_digest "$repo:latest") || continue
    if [[ "$current" == "${digests[i]}" && "$current" != "${previous[i]}" ]]; then
      if promote "$repo" "${previous[i]}" latest; then
        printf 'Restored `%s:latest`.\n' "$repo" >> "$summary"
      else
        printf 'Could not restore `%s:latest`. Use the recorded rollback command.\n' "$repo" >> "$summary"
      fi
    fi
  done
}
trap recover_latest EXIT

printf '### Docker promotion for %s\n\n' "$tag" >> "$summary"
for i in "${!repos[@]}"; do
  repo=${repos[i]}
  digest=${digests[i]}
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
  [[ "$(inspect_digest "$repo@$digest")" == "$digest" ]]
  if old=$(inspect_digest "$repo:latest" 2>&1); then
    [[ "$old" =~ ^sha256:[0-9a-f]{64}$ ]]
    previous[i]=$old
    printf -- '- `%s` previous latest `%s`. Restore with `docker buildx imagetools create -t %s:latest %s@%s`.\n' \
      "$repo" "$old" "$repo" "$repo" "$old" >> "$summary"
  elif [[ "$old" =~ (not[[:space:]]found|manifest[[:space:]]unknown|MANIFEST_UNKNOWN) ]]; then
    previous[i]=''
    printf -- '- `%s` has no previous latest.\n' "$repo" >> "$summary"
  else
    printf '%s\n' "$old" >&2
    exit 1
  fi
done

# Verify every version tag before advancing any mutable latest tag.
for i in "${!repos[@]}"; do
  promote "${repos[i]}" "${digests[i]}" "$tag"
done
for i in "${!repos[@]}"; do
  attempted+=("$i")
  promote "${repos[i]}" "${digests[i]}" latest
done
printf '\nPromoted version and latest tags in all enabled registries.\n' >> "$summary"
