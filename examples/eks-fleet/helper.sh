# shellcheck shell=bash
helper_overrides() {
  local name=$1 image=$2 sa=$3 root=$4 mode=$5 pg_sec=$6; shift 6
  local sec='{"runAsNonRoot":true,"runAsUser":1000,"runAsGroup":1000,"fsGroup":1000,"seccompProfile":{"type":"RuntimeDefault"}}'
  local csec='{"readOnlyRootFilesystem":true,"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}}'
  if [[ "$root" == "root" ]]; then
    sec='{"runAsUser":0}'
    csec='{"readOnlyRootFilesystem":false}'
  fi
  local with_stdin=true
  if [[ "$mode" == "nostdin" ]]; then with_stdin=false; fi
  jq -en --argjson private "$PG_PRIVATE" --arg n "$name" --arg img "$image" --arg sa "$sa" \
    --arg pgsec "$pg_sec" --argjson sec "$sec" --argjson csec "$csec" --argjson si "$with_stdin" --args '
    $ARGS.positional as $args |
    { spec: ({
        automountServiceAccountToken: false,
        securityContext: $sec,
        containers: [{
          name: $n, image: $img, args: $args, stdin: $si, stdinOnce: $si,
          securityContext: $csec,
          volumeMounts: [{ name: "tmp", mountPath: "/tmp" }]
        }],
        volumes: [{ name: "tmp", emptyDir: {} }]
      } + (if $sa != "" then { serviceAccountName: $sa } else {} end)
        + (if $si then {} else { activeDeadlineSeconds: 300 } end)) }
    | if $args[0] == "sources-v2" then . else
        ($sec.runAsUser == 0) as $root
        | .spec.volumes += [{name: "postgres", secret: {secretName: $pgsec, defaultMode: (if $root then 256 else 288 end)}}]
        | .spec.containers[0].volumeMounts += [{name: (if $root then "postgres" else $private.volume.name end),
                                              mountPath: "/run/hydra/postgres", readOnly: true}]
        | if $root then . else
            .spec.volumes += [$private.volume]
            | .spec.initContainers = [$private.init + {image: $img}]
          end
      end' -- "$@"
}

run_helper() {
  local name=$1 image=$2 mode=$5 ov
  local -a timeout_args=()
  ov=$(helper_overrides "$@") || return 1
  if [[ $name == hydra-cache-recover && -n ${CLOUD:-} ]]; then
    local reader
    timeout_args=(--pod-running-timeout=8m)
    reader=$(IMAGE="${CACHE_IMAGE:?}" nix_eval 'f.cacheReader { inherit image; cache = cfg.cache; }') || return 1
    ov=$(jq -ce --argjson r "$reader" '
      select(.spec.serviceAccountName == "hydra-cache-reader" and .spec.initContainers == null) |
      .spec.volumes += $r.volumes | .spec.initContainers = $r.initContainers' <<< "$ov") || return 1
  fi
  if [[ $mode == once ]]; then
    # Keep the create-only Pod and Kubernetes termination receipt across a
    # lost attachment or operator restart. Never delete a previous writer.
    "${KCTL[@]}" run "$name" -i --quiet --restart=Never "--image=$image" "--overrides=$ov"
    return
  fi
  # Never clear an occupied name. A failed create/attach may have left a Pod;
  # without confirmed ownership leave it for independent reconciliation.
  if [[ "$mode" == "nostdin" ]]; then
    # An attach can miss early output. Use the exit status (restart=Never),
    # then consume the entire completed log, not the attached stream.
    "${KCTL[@]}" run "$name" --restart=Never "--image=$image" "--overrides=$ov" \
      --attach --quiet --pod-running-timeout=5m >/dev/null || return 1
    "${KCTL[@]}" logs "$name" || return 1
    "${KCTL[@]}" delete pod "$name" --ignore-not-found >/dev/null
  else
    "${KCTL[@]}" run "$name" --rm -i --quiet --restart=Never "--image=$image" "--overrides=$ov" "${timeout_args[@]}"
  fi
}
