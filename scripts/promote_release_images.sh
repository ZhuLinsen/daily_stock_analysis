#!/usr/bin/env bash
set -euo pipefail

mode=${PROMOTE_MODE:-all}
while (( $# > 0 )); do
  case "$1" in
    --mode)
      [[ $# -ge 2 ]] || { echo "Missing value for --mode" >&2; exit 2; }
      mode=$2
      shift 2
      ;;
    --mode=*)
      mode=${1#--mode=}
      shift
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

case "$mode" in
  version|latest|all) ;;
  *)
    echo "Unsupported mode: $mode (expected: version, latest, or all)" >&2
    exit 2
    ;;
esac

repos=("${RELEASE_GHCR_REPO:?}")
digests=("${RELEASE_GHCR_DIGEST:?}")
if [[ -n "${RELEASE_DOCKERHUB_REPO:-}" ]]; then
  repos+=("$RELEASE_DOCKERHUB_REPO")
  digests+=("${RELEASE_DOCKERHUB_DIGEST:?}")
fi
tag=${RELEASE_TAG:?}
[[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]

summary=${GITHUB_STEP_SUMMARY:-/dev/stdout}

previous=()
attempted=()
higher_tags=()
target_tags=()
target_digests=()
needs_update=()
phase="init"

semver_gt() {
  local a=${1#v} b=${2#v}
  local a1 a2 a3 b1 b2 b3
  IFS=. read -r a1 a2 a3 <<< "$a"
  IFS=. read -r b1 b2 b3 <<< "$b"
  (( 10#$a1 > 10#$b1 )) && return 0
  (( 10#$a1 < 10#$b1 )) && return 1
  (( 10#$a2 > 10#$b2 )) && return 0
  (( 10#$a2 < 10#$b2 )) && return 1
  (( 10#$a3 > 10#$b3 ))
}

is_not_found_error() {
  local lower
  lower=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  [[ "$lower" =~ ((^|[^[:alnum:]])404([^[:alnum:]]|$)|not[[:space:]]found|manifest[[:space:]_]unknown|name[[:space:]_]unknown) ]]
}

inspect_digest() {
  local raw
  raw=$(docker buildx imagetools inspect "$1" --format '{{json .Manifest.Digest}}') || return $?
  raw=${raw//$'\r'/}
  printf '%s\n' "${raw//\"/}"
}

promote() {
  local repo=$1 digest=$2 ref=$3
  docker buildx imagetools create --prefer-index=false -t "${repo}:${ref}" "${repo}@${digest}"
  [[ "$(inspect_digest "${repo}:${ref}")" == "$digest" ]]
}

collect_higher_tags() {
  local raw_list=""
  if [[ -n "${RELEASE_STABLE_TAGS:-}" ]]; then
    raw_list+="${RELEASE_STABLE_TAGS}"$'\n'
  fi
  if [[ -n "${RELEASE_HIGHEST_STABLE_TAG:-}" ]]; then
    raw_list+="${RELEASE_HIGHEST_STABLE_TAG}"$'\n'
  fi
  if [[ -z "$raw_list" ]]; then
    return 0
  fi
  local normalized
  normalized=$(printf '%s' "$raw_list" | tr ',\r\n\t' '    ')
  local tokens=()
  IFS=' ' read -r -a tokens <<< "$normalized"
  local token existing duplicate i j tmp
  if (( ${#tokens[@]} > 0 )); then
    for token in "${tokens[@]}"; do
      [[ -n "$token" ]] || continue
      [[ "$token" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
      if ! semver_gt "$token" "$tag"; then
        continue
      fi
      duplicate=false
      if (( ${#higher_tags[@]} > 0 )); then
        for existing in "${higher_tags[@]}"; do
          if [[ "$existing" == "$token" ]]; then
            duplicate=true
            break
          fi
        done
      fi
      if [[ "$duplicate" == "false" ]]; then
        higher_tags+=("$token")
      fi
    done
  fi
  for (( i = 1; i < ${#higher_tags[@]}; i++ )); do
    tmp=${higher_tags[i]}
    j=$(( i - 1 ))
    while (( j >= 0 )) && semver_gt "$tmp" "${higher_tags[j]}"; do
      higher_tags[j + 1]=${higher_tags[j]}
      j=$(( j - 1 ))
    done
    higher_tags[j + 1]=$tmp
  done
}

resolve_latest_targets() {
  local i repo candidate cand_digest
  for i in "${!repos[@]}"; do
    repo=${repos[i]}
    target_tags[i]=$tag
    target_digests[i]=${digests[i]}
    if (( ${#higher_tags[@]} == 0 )); then
      continue
    fi
    for candidate in "${higher_tags[@]}"; do
      if cand_digest=$(inspect_digest "$repo:$candidate" 2>&1); then
        if [[ ! "$cand_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
          printf -- '- `%s:%s`: unexpected digest format `%s` while checking newer stable release. Aborting `latest` promotion.\n' \
            "$repo" "$candidate" "${cand_digest//$'\n'/ }" >> "$summary"
          printf 'Invalid digest for %s:%s: %s\n' "$repo" "$candidate" "$cand_digest" >&2
          return 1
        fi
        target_tags[i]=$candidate
        target_digests[i]=$cand_digest
        break
      elif is_not_found_error "$cand_digest"; then
        printf -- '- `%s`: ignoring newer stable release `%s` (no published image found at `%s:%s`).\n' \
          "$repo" "$candidate" "$repo" "$candidate" >> "$summary"
      else
        printf -- '- `%s:%s`: failed to inspect newer stable release (%s). Aborting `latest` promotion to avoid downgrading `latest`.\n' \
          "$repo" "$candidate" "${cand_digest//$'\n'/ }" >> "$summary"
        printf '%s\n' "$cand_digest" >&2
        return 1
      fi
    done
  done
}

inspect_current_latest() {
  local i repo digest old
  for i in "${!repos[@]}"; do
    repo=${repos[i]}
    digest=${target_digests[i]}
    if old=$(inspect_digest "$repo:latest" 2>&1); then
      [[ "$old" =~ ^sha256:[0-9a-f]{64}$ ]]
      previous[i]=$old
      if [[ "$old" == "$digest" ]]; then
        needs_update[i]=false
      else
        needs_update[i]=true
      fi
    elif is_not_found_error "$old"; then
      previous[i]=''
      needs_update[i]=true
    else
      printf -- '- `%s:latest`: failed to inspect previous `latest` (%s). Aborting `latest` promotion; version tags remain intact and manual check is required.\n' \
        "$repo" "${old//$'\n'/ }" >> "$summary"
      printf '%s\n' "$old" >&2
      return 1
    fi
  done
}

recover_latest() {
  local rc=$?
  if (( rc == 0 )); then
    return
  fi
  set +e
  if [[ "$phase" == "version" ]]; then
    printf '\nDocker version tag promotion failed for `%s`. Inspect version tags and digests in each enabled registry before rerunning this release.\n' "$tag" >> "$summary"
    return
  fi
  printf '\nDocker `latest` promotion failed for `%s`. Version tags remain published; review per-registry `latest` recovery results below.\n' "$tag" >> "$summary"
  if (( ${#attempted[@]} == 0 )); then
    printf -- '- No `latest` tag was modified before failure.\n' >> "$summary"
    return
  fi
  local i repo current
  for i in "${attempted[@]}"; do
    repo=${repos[i]}
    if [[ -z "${previous[i]:-}" ]]; then
      printf -- '- `%s:latest`: skipped restore (first release; no previous `latest` digest existed — manual check required).\n' "$repo" >> "$summary"
      continue
    fi
    if ! current=$(inspect_digest "$repo:latest" 2>&1); then
      printf -- '- `%s:latest`: **manual check required** — failed to inspect current `latest` during rollback (%s). Verify and restore manually if needed: `docker buildx imagetools create --prefer-index=false -t %s:latest %s@%s`.\n' \
        "$repo" "${current//$'\n'/ }" "$repo" "$repo" "${previous[i]}" >> "$summary"
      continue
    fi
    if [[ "$current" == "${target_digests[i]}" && "$current" != "${previous[i]}" ]]; then
      if promote "$repo" "${previous[i]}" latest; then
        printf -- '- `%s:latest`: Restored to `%s`.\n' "$repo" "${previous[i]}" >> "$summary"
      else
        printf -- '- `%s:latest`: **manual check required** — could not restore `latest` to `%s`. Use the recorded rollback command.\n' \
          "$repo" "${previous[i]}" >> "$summary"
      fi
    elif [[ "$current" == "${previous[i]}" ]]; then
      printf -- '- `%s:latest`: skipped restore (already at previous digest `%s`).\n' "$repo" "${previous[i]}" >> "$summary"
    else
      printf -- '- `%s:latest`: skipped restore (currently points to `%s`, not `%s`; manual check recommended).\n' \
        "$repo" "$current" "${target_digests[i]}" >> "$summary"
    fi
  done
}
trap recover_latest EXIT

for i in "${!repos[@]}"; do
  [[ "${digests[i]}" =~ ^sha256:[0-9a-f]{64}$ ]]
done

if [[ "$mode" == "version" || "$mode" == "all" ]]; then
  phase="version"
  printf '### Docker version tag promotion for %s\n\n' "$tag" >> "$summary"
  for i in "${!repos[@]}"; do
    repo=${repos[i]}
    digest=${digests[i]}
    [[ "$(inspect_digest "$repo@$digest")" == "$digest" ]]
    promote "$repo" "$digest" "$tag"
    printf -- '- `%s:%s` verified at `%s`.\n' "$repo" "$tag" "$digest" >> "$summary"
  done
  if [[ "$mode" == "version" ]]; then
    printf '\nPromoted version tag `%s` in all enabled registries.\n' "$tag" >> "$summary"
    exit 0
  fi
fi

phase="latest"
printf '\n### Docker latest promotion for %s\n\n' "$tag" >> "$summary"
collect_higher_tags
resolve_latest_targets

for i in "${!repos[@]}"; do
  repo=${repos[i]}
  digest=${target_digests[i]}
  [[ "$(inspect_digest "$repo@$digest")" == "$digest" ]]
  [[ "$(inspect_digest "$repo:${target_tags[i]}")" == "$digest" ]]
done

inspect_current_latest

any_update=false
any_converged=false
for i in "${!repos[@]}"; do
  repo=${repos[i]}
  resolved_tag=${target_tags[i]}
  resolved_digest=${target_digests[i]}
  if [[ "${needs_update[i]}" == "true" ]]; then
    any_update=true
    if [[ "$resolved_tag" != "$tag" ]]; then
      any_converged=true
      printf -- '- `%s:latest`: converging to newer image-ready stable release `%s` (`%s`) instead of `%s`.\n' \
        "$repo" "$resolved_tag" "$resolved_digest" "$tag" >> "$summary"
    fi
    if [[ -n "${previous[i]:-}" ]]; then
      printf -- '- `%s` previous latest `%s`. Restore with `docker buildx imagetools create --prefer-index=false -t %s:latest %s@%s`.\n' \
        "$repo" "${previous[i]}" "$repo" "$repo" "${previous[i]}" >> "$summary"
    else
      printf -- '- `%s` has no previous latest.\n' "$repo" >> "$summary"
    fi
  else
    if [[ "$resolved_tag" != "$tag" ]]; then
      printf -- '- `%s:latest`: skipped update — newer image-ready stable release `%s` (`%s`) is already active.\n' \
        "$repo" "$resolved_tag" "$resolved_digest" >> "$summary"
    else
      printf -- '- `%s:latest`: skipped update — `%s` (`%s`) is already active.\n' \
        "$repo" "$resolved_tag" "$resolved_digest" >> "$summary"
    fi
  fi
done

if [[ "$any_update" != "true" ]]; then
  printf '\nSkipped `latest` promotion for `%s`: all enabled registries already point to their highest image-ready stable release. Version tags remain unchanged.\n' \
    "$tag" >> "$summary"
  exit 0
fi

for i in "${!repos[@]}"; do
  if [[ "${needs_update[i]}" != "true" ]]; then
    continue
  fi
  attempted+=("$i")
  promote "${repos[i]}" "${target_digests[i]}" latest
done

for i in "${!repos[@]}"; do
  if [[ "${needs_update[i]}" == "true" ]]; then
    printf -- '- `%s:latest` updated to `%s` (`%s`).\n' \
      "${repos[i]}" "${target_tags[i]}" "${target_digests[i]}" >> "$summary"
  fi
done

if [[ "$any_converged" == "true" ]]; then
  printf '\nCompleted `latest` promotion/convergence for `%s` across enabled registries.\n' "$tag" >> "$summary"
else
  printf '\nPromoted `latest` in enabled registries for `%s`.\n' "$tag" >> "$summary"
fi
