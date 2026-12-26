{ pkgs, source }:
let
  fleetOperator = import ../modules/ec2/fleet-operator.nix { inherit pkgs source; };
  staticOperator = import ../modules/ec2/static-operator.nix { inherit pkgs; };
  renderer = import ./eks-renderer.nix { inherit (pkgs) lib; };
  # Only include the operator client, not diagnostic SQL and test injectors.
  smoke = pkgs.runCommand "hydra-eks-smoke" { } ''
    mkdir "$out"
    cp ${../examples/eks-fleet/smoke.py} "$out/smoke.py"
    cp ${../modules/hydra/runner.py} "$out/runner.py"
  '';
  deployEksFleet = pkgs.writeShellApplication {
    name = "hydra-deploy-eks-fleet";
    runtimeInputs = with pkgs; [
      awscli2
      coreutils
      curl
      diffutils
      gawk
      jq
      kubectl
      kubernetes-helm
      nix
      openssl
      opentofu
      skopeo
      python3
    ];
    text = ''
      umask 077

      CHART="https://github.com/kubernetes/autoscaler/releases/download/cluster-autoscaler-chart-9.61.0/cluster-autoscaler-9.61.0.tgz"
      CHART_DIGEST="53a7e45c346626b9d0ff026f3aca9835b67f5abf95afbb9ef1318027ed528779"
      ALB_CHART="https://aws.github.io/eks-charts/aws-load-balancer-controller-3.8.0.tgz"
      ALB_CHART_DIGEST="a221ea52eecf64f9a9006b608c029fc8c263c2a289af035d267a9c57a116aa79"
      RDS_CA_URL="https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem"
      TF_DIR="examples/eks-fleet"
      NS="hydra-fleet"
      STATE_DIR=".aws-local/eks-fleet"
      CONTEXT=""

      usage() {
        cat >&2 <<'USAGE'
      Usage: nix run .#deploy-eks-fleet -- --context CTX [--state-dir DIR] COMMAND [ARGS...]
      Commands:
        rds-bootstrap --image DIGEST [--repair-legacy-passwords]
        install --image DIGEST --worker-image DIGEST --signing-key PATH [--adopt-legacy | --stop-after-roster]
                [--staging-cache-url URL --staging-public-key KEY [--staging-netrc PATH] [--staging-ca PATH]]
        status [--port 18080] [--url HTTPS_URL]
        smoke --signing-key PATH [--image DIGEST] [--port 18080] [--url HTTPS_URL]
        inspect-assignment --lane {a|b} --trigger-id ID
        replan-unused --lane {a|b} --trigger-id ID --claimant C [--fallback C]
        replan-quiesced --lane {a|b} --trigger-id ID --claimant C --fallback C [--vanished-pod-uid UID]
        replan-lost --lane {a|b} --trigger-id ID --claimant C --vanished-pod-uid UID [--fallback C]
        recover-cache --image DIGEST --lane {a|b} --trigger-id ID --signing-public-key KEY
      USAGE
        exit 2
      }

      while [[ $# -gt 0 ]]; do
        case "$1" in
          --context) CONTEXT=$2; shift 2 ;;
          --state-dir) STATE_DIR=$2; shift 2 ;;
          *) break ;;
        esac
      done
      [[ -n "$CONTEXT" && $# -gt 0 ]] || usage
      CMD=$1; shift

      [[ -f "$TF_DIR/main.tf" ]] || { echo "Run from the repository root." >&2; exit 1; }
      SETTINGS=$(tofu -chdir="$TF_DIR" output -json eks_fleet)
      jq -e '.writer and .rds_admin_secret_arn and .vpc_cidr and (.worker_capacity | type == "object" and length > 0)' <<< "$SETTINGS" >/dev/null \
        || { echo "Apply $TF_DIR with OpenTofu first." >&2; exit 1; }

      CLUSTER=$(jq -er .cluster <<< "$SETTINGS")
      REGION=$(jq -er .region <<< "$SETTINGS")
      REPO=$(jq -er .repository <<< "$SETTINGS")
      WRITER=$(jq -er .writer <<< "$SETTINGS")
      BUCKET=$(jq -er .cache_bucket <<< "$SETTINGS")
      ENDPOINT=$(jq -er .endpoint <<< "$SETTINGS")
      VPC_ID=$(jq -er .vpc_id <<< "$SETTINGS")
      VPC_CIDR=$(jq -er .vpc_cidr <<< "$SETTINGS")

      STATE_DIR=$(realpath -m "$STATE_DIR")
      mkdir -p "$STATE_DIR"
      KCTL=(kubectl --context "$CONTEXT" -n "$NS")
      [[ "$(kubectl --context "$CONTEXT" config view --minify -o jsonpath='{.clusters[0].cluster.server}')" == "$ENDPOINT" ]] \
        || { echo "Kubernetes context does not match Terraform cluster endpoint." >&2; exit 1; }

      HYDRA_POOLS=$(jq -c .builder_pools <<< "$SETTINGS")
      HYDRA_SHARED_EVALUATION=$(jq -c '
        if has("shared_evaluation") then .shared_evaluation else false end |
        if type == "boolean" then . else error("Invalid shared_evaluation") end' <<< "$SETTINGS")
      export HYDRA_POOLS HYDRA_SHARED_EVALUATION
      nix_eval() {
        nix --extra-experimental-features 'nix-command' eval --store dummy:// --impure --json \
          --expr "let f = import ${renderer} { lib = import ${pkgs.path}/lib; builderPools = builtins.fromJSON (builtins.getEnv \"HYDRA_POOLS\");
            sharedEvaluation = builtins.fromJSON (builtins.getEnv \"HYDRA_SHARED_EVALUATION\"); }; in $1"
      }

      # Keep the shared renderer (including K3s) fixed by default. Only
      # the EKS service lists may be passed through this overlay.
      HYDRA_CONTROL=$(jq -ce '{control_cpu_targets,listener_cpu_targets,service_groups}' <<< "$SETTINGS")
      export HYDRA_CONTROL
      render_services() {
        nix_eval "let overlay = import ${../examples/eks-fleet/control-scaling.nix} {
          lib = import ${pkgs.path}/lib;
          budget = builtins.fromJSON (builtins.readFile ${../examples/eks-fleet/control-capacity.json});
          settings = builtins.fromJSON (builtins.getEnv \"HYDRA_CONTROL\");
        }; in overlay ($1)"
      }
      control_install() {
        python3 ${../examples/eks-fleet/control-install.py} "$1" ${../examples/eks-fleet/control-capacity.json} "''${KCTL[@]}"
      }

      # Terraform addresses physical groups, Hydra addresses logical slots.
      # Only the original two-worker output used one min_size per worker.
      INVENTORY=$(nix_eval '{ inherit (f) poolFor slots claimants baseline; }' | jq -ce --argjson cfg "$SETTINGS" '
        $cfg.worker_capacity as $capacity |
        if (.slots | length) < 2 then error("Deployment requires at least two logical workers") end |
        if ([.poolFor[]] | unique) != ($capacity | keys) then error("Builder pool mismatch") else . end |
        if $cfg.builder_pools == null then
          .baseline = [$capacity | to_entries[] | select(.value.min_size > 0) | .key]
        elif any($capacity | to_entries[]; .key as $k | .value as $v | $cfg.builder_pools[$k] as $p |
          [$p.min_nodes,$p.max_nodes,$p.warm_workers,$p.worker_slots,$p.capacity_type] !=
          [$v.min_size,$v.max_size,$v.warm_workers,$v.worker_slots,$v.capacity_type])
        then error("Inconsistent builder capacity") else . end')
      WARM_JSON=$(jq -c .baseline <<< "$INVENTORY")

      check_claimants() {
        jq -e --arg c "$CLAIMANT" --arg fallback "$FALLBACK" '
          .claimants | (index($c) != null) and $c != $fallback and
          ($fallback == "" or index($fallback) != null)' <<< "$INVENTORY" >/dev/null || {
            echo 'Expected distinct configured claimant IDs. See status.' >&2; exit 1; }
      }

      operation_for() {
        jq -er --arg c "$1" '
          [.slots[] | select(.claimant == $c) | .operation] |
          select(length == 1) | .[0] | select(type == "string" and test("^[0-9]+$"))' <<< "$INVENTORY"
      }

      inspect_assignment() {
        local observed
        if ! observed=$("''${KCTL[@]}" exec -i "$POD" -c scheduler -- /bin/bash -s -- "$LANE" "$TID" \
              < ${../examples/eks-fleet/inspect-assignment.sh} |
            python3 ${../examples/eks-fleet/replan.py} inspect "$1" "$LANE" "$TID" "''${2:-}" "''${3:-}" "''${4:-}" "''${5:-}"); then
          echo 'Cannot verify grant. No retirement sent.' >&2
          return 1
        fi
        printf '%s\n' "$observed"
      }

      run_retirement() {
        local operation="" reply current expected
        current=$(operation_for "$CLAIMANT")
        expected=$(inspect_assignment "$1" "$CLAIMANT" "$current" "''${2:-}" "$FALLBACK")
        if [[ -n "$FALLBACK" ]]; then
          operation=$(operation_for "$FALLBACK")
        fi
        # Keep pipefail and withhold success even if the connection fails
        # *after* printing a syntactically complete replacement response.
        if ! reply=$("''${KCTL[@]}" exec "$POD" -c scheduler -- "''${args[@]}" |
            python3 ${../examples/eks-fleet/replan.py} check "$1" "$FALLBACK" "$operation" "$expected"); then
          echo 'Unconfirmed replan. Check the original request and ledger; do not blindly retry.' >&2
          exit 1
        fi
        printf '%s\n' "$reply"
      }

      check_digest() {
        local pat="^''${REPO}@sha256:[0-9a-f]{64}$"
        [[ "$1" =~ $pat ]] || { echo "$2 must be an immutable digest in $REPO" >&2; exit 1; }
      }

      ensure_ca() {
        if [[ ! -s "$STATE_DIR/ca.pem" ]]; then
          curl -fsS "$RDS_CA_URL" -o "$STATE_DIR/ca.pem.new"
          mv "$STATE_DIR/ca.pem.new" "$STATE_DIR/ca.pem"
        fi
      }

      ${builtins.readFile ../examples/eks-fleet/db-credentials.sh}

      PG_PRIVATE=${pkgs.lib.escapeShellArg (builtins.toJSON (import ../examples/eks-fleet/private-postgres.nix))}
      ${builtins.readFile ../examples/eks-fleet/helper.sh}
      ${builtins.readFile ../examples/eks-fleet/installation.sh}

      prepare_recovery() {
        local receipts="$STATE_DIR/fleet-receipts.json"
        [[ -r "$receipts" ]] || { echo "Run install first so $receipts exists." >&2; return 1; }
        RECOVERY_INPUTS=$(python3 ${smoke}/smoke.py recovery-inputs < "$receipts")
      }

      recover_cache() {
        local lane=$1 tid=$2 profile history reply
        shift 2
        history=$(jq -er --arg lane "$lane" '.[$lane].managedWarmQueue.wireHistory' <<< "$RECOVERY_INPUTS")
        profile=$(HYDRA_RECEIPTS="$RECOVERY_INPUTS" HYDRA_PUB="$PUB" nix_eval "
          let r = builtins.fromJSON (builtins.getEnv \"HYDRA_RECEIPTS\");
          in f.recoveryConfig {
            receipt = r.''${lane};
            cacheBucket = \"$BUCKET\";
            region = \"$REGION\";
            trustedPublicKey = builtins.getEnv \"HYDRA_PUB\";
            directory = \"/tmp/recovery\";
          }")
        # A complete-looking line followed by a transport error is not a receipt.
        reply=$(run_helper hydra-cache-recover "$IMAGE" hydra-cache-reader root stdin hydra-postgres-control recover-cache "$tid" <<< "$profile")
        python3 ${smoke}/smoke.py recover "$history" "$@" <<< "$reply"
      }

      coordinator_pod() {
        "''${KCTL[@]}" get pods -l app.kubernetes.io/name=coordinator -o json \
          | jq -r '([.items[] | select((.status.conditions // []) | any(.type == "Ready" and .status == "True")) | .metadata.name][0]) // ""'
      }

      case "$CMD" in
        rds-bootstrap)
          IMAGE=""; DB_MODE=bootstrap
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --image) IMAGE=$2; shift 2 ;;
              --repair-legacy-passwords) DB_MODE=repair; shift ;;
              *) usage ;;
            esac
          done
          check_digest "$IMAGE" "--image"
          ensure_ca; prepare_db_passwords "$DB_MODE"
          SECRET_ARN=$(jq -er .rds_admin_secret_arn <<< "$SETTINGS")
          ADMIN_PW=$(aws --region "$REGION" secretsmanager get-secret-value --secret-id "$SECRET_ARN" --query SecretString --output text | jq -er .password)
          esc_pgpass() { local v=''${1//\\/\\\\}; printf '%s' "''${v//:/\\:}"; }
          tmp=$(mktemp -d)
          TMP_SECRET=hydra-rds-bootstrap-tmp
          cleanup_rds() {
            rm -rf "$tmp"
            "''${KCTL[@]}" delete pod hydra-rds-bootstrap --ignore-not-found >/dev/null 2>&1 || true
            "''${KCTL[@]}" delete secret "$TMP_SECRET" --ignore-not-found >/dev/null 2>&1 || true
          }
          trap cleanup_rds EXIT
          printf '%s:5432:*:hydra_admin:%s\n' "$WRITER" "$(esc_pgpass "$ADMIN_PW")" > "$tmp/pgpass"
          kubectl --context "$CONTEXT" create namespace "$NS" --dry-run=client -o yaml | kubectl --context "$CONTEXT" apply -f - >/dev/null
          bootstrap_secret | "''${KCTL[@]}" create -f - >/dev/null
          ov=$(bootstrap_overrides ${../examples/eks-fleet/bootstrap-login.sh})
          "''${KCTL[@]}" delete pod hydra-rds-bootstrap --ignore-not-found >/dev/null 2>&1 || true
          "''${KCTL[@]}" run hydra-rds-bootstrap --rm -i --quiet --restart=Never "--image=$IMAGE" "--overrides=$ov" < ${../modules/hydra/bootstrap-rds.sql}
          if [[ $DB_MODE == repair ]]; then
            finish_db_repair
            echo "Repaired and verified the four database logins. Run rds-bootstrap normally before install."
            exit 0
          fi
          echo "Bootstrapped least-privilege roles (hydra_control, hydra_worker, hydra_eval_a, hydra_eval_b) and all 7 PostgreSQL databases on RDS."
          ;;

        install)
          # Older outputs could promise multiple logical workers but cap
          # their physical pool at one node. Keep inspection/recovery usable.
          jq -e '.builder_pools == null or ([.builder_pools[].max_nodes] | add) >= 2' <<< "$SETTINGS" >/dev/null || {
            echo 'Installation requires capacity for at least two builder nodes.' >&2; exit 1; }
          IMAGE=""; WORKER_IMAGE=""; SIGNING_KEY=""; ADOPT_LEGACY=false; STOP_AFTER_ROSTER=false
          STAGING_URL=""; STAGING_PUB=""; STAGING_NETRC=""; STAGING_CA=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --image) IMAGE=$2; shift 2 ;;
              --worker-image) WORKER_IMAGE=$2; shift 2 ;;
              --adopt-legacy) ADOPT_LEGACY=true; shift ;;
              --stop-after-roster) STOP_AFTER_ROSTER=true; shift ;;
              --signing-key) SIGNING_KEY=$2; shift 2 ;;
              --staging-cache-url) STAGING_URL=$2; shift 2 ;;
              --staging-public-key) STAGING_PUB=$2; shift 2 ;;
              --staging-netrc) STAGING_NETRC=$2; shift 2 ;;
              --staging-ca) STAGING_CA=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          check_digest "$IMAGE" "--image"
          check_digest "$WORKER_IMAGE" "--worker-image"
          if jq -e '.listener_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; then
            if [[ -z "$STAGING_URL" || -z "$STAGING_PUB" ]] || ! jq -e '.control_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; then
              echo 'Listener growth requires elastic controls and external staging with a pinned key.' >&2
              exit 1
            fi
            HYDRA_STAGING_URL="$STAGING_URL" HYDRA_STAGING_PUB="$STAGING_PUB" control_install check-staging
          fi
          if jq -e '.control_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; then
            [[ $ADOPT_LEGACY == false ]] || {
              echo 'Control autoscaling requires a fresh installation; cannot adopt legacy workloads.' >&2; exit 1; }
            # Check the overlay and metrics API before bootstrap can create a
            # history. A node sample isn't proof that an HPA has Pod metrics;
            # also require ScalingActive from each HPA after rollout.
            render_services '{ items = []; }' >/dev/null
            "''${KCTL[@]}" get --raw /apis/metrics.k8s.io/v1beta1/nodes | jq -es '
              length == 1 and (.[0] | .kind == "NodeMetricsList" and
              any(.items[]; .usage.cpu | type == "string" and length > 0))' >/dev/null || {
                echo 'Expected a working resource metrics API before enabling control autoscaling.' >&2; exit 1; }
          fi
          if [[ $STOP_AFTER_ROSTER == true ]]; then
            [[ $ADOPT_LEGACY == false ]] || usage
            require_unstarted_fleet
          fi
          [[ -r "$SIGNING_KEY" ]] || { echo "Missing readable --signing-key" >&2; exit 1; }
          # Both sides must opt in. The helper gets no database credentials.
          # A fresh v1 bootstrap would otherwise create incompatible journals
          # before the v2 installation check could reject the ledger policy.
          if ! SOURCES=$(run_helper hydra-fleet-sources "$IMAGE" "" nonroot nostdin "" sources-v2 |
            python3 ${../examples/eks-fleet/sources.py} '${builtins.toJSON (import ../modules/hydra/demo.nix).evaluationArgs}'); then
            echo 'Expected a registration-v2 control image before bootstrap.' >&2
            exit 1
          fi
          ensure_ca; prepare_db_passwords install

          HOSTNAME=$(jq -r '.hostname // ""' <<< "$SETTINGS")
          CERT_ARN=$(jq -r '.certificate_arn // ""' <<< "$SETTINGS")
          ZONE_ID=$(jq -r '.route53_zone_id // ""' <<< "$SETTINGS")
          ALB_CIDR="null"
          if [[ -n "$HOSTNAME" && -n "$CERT_ARN" ]]; then ALB_CIDR=$(jq -n --arg c "$VPC_CIDR" '$c'); fi
          BUILTIN_STAGING=true
          if [[ -n "$STAGING_URL" ]]; then BUILTIN_STAGING=false; fi

          # rds-bootstrap owns namespace creation. Never update workloads,
          # install charts or publish permanent Secrets until admission passes.
          tmp=$(mktemp -d)
          owns_bootstrap=false
          cleanup_install() {
            rm -rf "$tmp"
            if [[ $owns_bootstrap == true ]]; then
              "''${KCTL[@]}" delete secret hydra-postgres-bootstrap --ignore-not-found >/dev/null || echo 'Remove the temporary bootstrap Secret before retrying.' >&2
            fi
          }
          trap cleanup_install EXIT
          pending_secrets=()
          render_db_services
          for role in "''${db_roles[@]}"; do
            name=hydra-postgres-$role
            stage_secret "$name" "--from-file=pg_service.conf=$tmp/pg-$role.conf" "--from-file=ca.pem=$STATE_DIR/ca.pem"
          done
          CACHE_PUB=$(nix --extra-experimental-features nix-command key convert-secret-to-public < "$SIGNING_KEY")
          stage_secret hydra-cache-key "--from-file=signing-key=$SIGNING_KEY"
          INPUT_SECRET="null"; INPUT_CA_SECRET="null"
          if [[ -n "$STAGING_URL" ]]; then
            [[ -n "$STAGING_PUB" ]] || { echo "Supply --staging-public-key with --staging-cache-url." >&2; exit 1; }
            ADV_CACHES='{ builder = builtins.getEnv "HYDRA_STAGING_URL"; }'
            TRUSTED_KEYS='[ (builtins.getEnv "HYDRA_STAGING_PUB") ]'
            if [[ -n "$STAGING_NETRC" ]]; then
              stage_secret hydra-input-cache-netrc "--from-file=netrc=$STAGING_NETRC"
              INPUT_SECRET='"hydra-input-cache-netrc"'
            fi
            if [[ -n "$STAGING_CA" ]]; then
              stage_secret hydra-input-cache-ca "--from-file=ca.crt=$STAGING_CA"
              INPUT_CA_SECRET='"hydra-input-cache-ca"'
            fi
          else
            if [[ ! -e "$STATE_DIR/staging-signing-key" ]]; then
              existing=$("''${KCTL[@]}" get secret hydra-staging-key --ignore-not-found -o name)
              if [[ -n $existing || -e $STATE_DIR/fleet-receipts.json || -e $STATE_DIR/fleet-receipts.pending.json ]]; then
                echo 'Restore the original staging signing key before reinstalling.' >&2; exit 1
              fi
              (set -o noclobber; nix --extra-experimental-features nix-command key generate-secret --key-name "$CLUSTER-staging-1" > "$STATE_DIR/staging-signing-key")
            fi
            STAGING_PUB=$(nix --extra-experimental-features nix-command key convert-secret-to-public < "$STATE_DIR/staging-signing-key")
            stage_secret hydra-staging-key "--from-file=signing-key=$STATE_DIR/staging-signing-key"
            ADV_CACHES='{ builder = f.stagingUrl; }'
            TRUSTED_KEYS='[ (builtins.getEnv "HYDRA_STAGING_PUB") ]'
          fi

          # Pin the profile and node groups, not the tunable CPU targets.
          # Omit the binding entirely for pre-existing fixed-size fleets.
          BINDINGS=$(jq -ce --arg cacheKey "$CACHE_PUB" --arg stagingKey "$STAGING_PUB" \
            --arg url "$STAGING_URL" --argjson netrc "$INPUT_SECRET" --argjson ca "$INPUT_CA_SECRET" '
            {cluster,endpoint,region,writer,cache_bucket,cacheKey:$cacheKey,
             staging:{key:$stagingKey,url:$url,netrc:$netrc,ca:$ca}} +
            (if .control_cpu_targets == null then {} else
               {controlScaling:{profile:(if .listener_cpu_targets == null then "cpu-v1" else "grow-listeners-v1" end),groups:.service_groups}} end)' <<< "$SETTINGS")
          cat "$tmp/pg-control.conf" "$tmp/pg-eval-a.conf" "$tmp/pg-eval-b.conf" > "$tmp/pg-bootstrap.conf"
          "''${KCTL[@]}" create secret generic hydra-postgres-bootstrap \
            "--from-file=pg_service.conf=$tmp/pg-bootstrap.conf" "--from-file=ca.pem=$STATE_DIR/ca.pem" >/dev/null
          owns_bootstrap=true
          prepare_fleet
          "''${KCTL[@]}" delete secret hydra-postgres-bootstrap >/dev/null
          owns_bootstrap=false
          candidate=$RECEIPTS
          if [[ -e $PENDING ]]; then candidate=$PENDING; fi
          WORKERS_JSON=$(HYDRA_RECEIPTS="$candidate" HYDRA_WARM="$WARM_JSON" HYDRA_STAGING_URL="$STAGING_URL" HYDRA_STAGING_PUB="$STAGING_PUB" nix_eval "
            let r = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_RECEIPTS\"));
            in f.mkBuilders {
              workerImage = \"$WORKER_IMAGE\";
              receiptA = r.receipt_a;
              cacheBucket = \"$BUCKET\";
              region = \"$REGION\";
              warmWorkers = builtins.fromJSON (builtins.getEnv \"HYDRA_WARM\");
              advertisedDerivationCaches = $ADV_CACHES;
              trustedPublicKeys = $TRUSTED_KEYS;
              inputCacheSecret = $INPUT_SECRET;
              inputCacheCaSecret = $INPUT_CA_SECRET;
            }")
          apply_builders preflight
          ZONES_JSON=$(jq -c .zones <<< "$SETTINGS")

          EVALUATORS_JSON=$(HYDRA_RECEIPTS="$candidate" HYDRA_ZONES="$ZONES_JSON" render_services "
            let r = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_RECEIPTS\"));
            in f.mkEvaluators {
              image = \"$IMAGE\";
              authorities = r.authorities;
              sources = r.sources;
              zones = builtins.fromJSON (builtins.getEnv \"HYDRA_ZONES\");
            }")
          control_install preflight <<< "$EVALUATORS_JSON"
          for secret in "''${pending_secrets[@]}"; do
            "''${KCTL[@]}" create -f "$secret" >/dev/null
          done
          complete_fleet
          if [[ $STOP_AFTER_ROSTER == true ]]; then
            confirm_staged_fleet
            echo 'Rosters witnessed. No workloads started. Keep ingress fenced and independently verify the unused history.'
            exit 0
          fi

          render_services "f.mkFoundation { image = \"$IMAGE\"; albVpcCidr = $ALB_CIDR; includeBuiltInStaging = $BUILTIN_STAGING; }" \
            | control_install apply

          curl -fsSL "$CHART" -o "$tmp/ca.tgz"
          [[ "$(sha256sum "$tmp/ca.tgz" | awk '{print $1}')" == "$CHART_DIGEST" ]] || { echo "Cluster Autoscaler digest mismatch." >&2; exit 1; }
          helm --kube-context "$CONTEXT" -n kube-system upgrade --install hydra-node-autoscaler "$tmp/ca.tgz" \
            --set-string "autoDiscovery.clusterName=$CLUSTER" \
            --set-string "awsRegion=$REGION" \
            --set-string "rbac.serviceAccount.name=hydra-node-autoscaler" \
            --set-string "cloudProvider=aws" \
            --set-string "autoDiscovery.tags[0]=k8s.io/cluster-autoscaler/enabled" \
            --set-string "autoDiscovery.tags[1]=k8s.io/cluster-autoscaler/$CLUSTER" \
            --set-string "autoDiscovery.tags[2]=HydraBuilderGroup" \
            --set-string "extraArgs.scale-down-unneeded-time=2m" --wait --timeout=5m

          if [[ -n "$HOSTNAME" && -n "$CERT_ARN" ]]; then
            curl -fsSL "$ALB_CHART" -o "$tmp/alb.tgz"
            [[ "$(sha256sum "$tmp/alb.tgz" | awk '{print $1}')" == "$ALB_CHART_DIGEST" ]] || { echo "AWS Load Balancer Controller digest mismatch." >&2; exit 1; }
            helm --kube-context "$CONTEXT" -n kube-system upgrade --install aws-load-balancer-controller "$tmp/alb.tgz" \
              --set-string "clusterName=$CLUSTER" \
              --set-string "region=$REGION" \
              --set-string "vpcId=$VPC_ID" \
              --set-string "serviceAccount.name=aws-load-balancer-controller" --wait --timeout=5m
          fi

          "''${KCTL[@]}" rollout status deployment/highs --timeout=600s
          if [[ "$BUILTIN_STAGING" == "true" ]]; then "''${KCTL[@]}" rollout status deployment/staging-cache --timeout=600s; fi

          control_install apply <<< "$EVALUATORS_JSON"
          "''${KCTL[@]}" rollout status deployment/eval-a --timeout=600s
          "''${KCTL[@]}" rollout status deployment/eval-b --timeout=600s

          apply_builders
          HN_EXPR="null"
          if [[ -n "$HOSTNAME" ]]; then HN_EXPR="\"$HOSTNAME\""; fi
          CA_EXPR="null"
          if [[ -n "$CERT_ARN" ]]; then CA_EXPR="\"$CERT_ARN\""; fi

          HYDRA_RECEIPTS="$RECEIPTS" HYDRA_WARM="$WARM_JSON" HYDRA_UIDS="$DEPLOYMENT_UIDS" render_services "
            let r = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_RECEIPTS\"));
            in f.mkControlPlane {
              image = \"$IMAGE\";
              receiptA = r.receipt_a;
              receiptB = r.receipt_b;
              inherit (r) authorities sources;
              deploymentUids = builtins.fromJSON (builtins.getEnv \"HYDRA_UIDS\");
              warmWorkers = builtins.fromJSON (builtins.getEnv \"HYDRA_WARM\");
              hostname = $HN_EXPR;
              certificateArn = $CA_EXPR;
              albVpcCidr = $ALB_CIDR;
            }" | control_install apply

          for dep in scaler coordinator gateway; do
            "''${KCTL[@]}" rollout status "deployment/$dep" --timeout=600s
          done

          if [[ -n "$HOSTNAME" && -n "$CERT_ARN" && -n "$ZONE_ID" ]]; then
            ALB_DNS=""
            for _ in $(seq 1 60); do
              ALB_DNS=$("''${KCTL[@]}" get ingress gateway -o jsonpath='{.status.loadBalancer.ingress[0].hostname}' 2>/dev/null || true)
              [[ -n "$ALB_DNS" ]] && break
              sleep 5
            done
            [[ -n "$ALB_DNS" ]] || { echo "Timed out waiting for ALB Ingress hostname." >&2; exit 1; }
            ALB_ZONE_ID=$(aws --region "$REGION" elbv2 describe-load-balancers \
              --query "LoadBalancers[?DNSName=='$ALB_DNS'].CanonicalHostedZoneId | [0]" \
              --output text)
            [[ -n "$ALB_ZONE_ID" && "$ALB_ZONE_ID" != "None" ]] \
              || { echo "Could not resolve ALB canonical hosted zone ID for $ALB_DNS." >&2; exit 1; }
            CHANGE=$(jq -n --arg name "$HOSTNAME" --arg target "$ALB_DNS" --arg alb_zone "$ALB_ZONE_ID" '{
              Changes: [{
                Action: "UPSERT",
                ResourceRecordSet: {
                  Name: $name, Type: "A",
                  AliasTarget: {
                    HostedZoneId: $alb_zone,
                    DNSName: $target,
                    EvaluateTargetHealth: true
                  }
                }
              }]
            }')
            aws --region "$REGION" route53 change-resource-record-sets --hosted-zone-id "$ZONE_ID" --change-batch "$CHANGE" >/dev/null
            echo "Upserted private Route 53 A alias $HOSTNAME -> $ALB_DNS"
          fi
          ;;

        status)
          PORT=18080; BASE_URL=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --port) PORT=$2; shift 2 ;;
              --url) BASE_URL=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          "''${KCTL[@]}" get deployments,pods -o wide
          if jq -e '.control_cpu_targets != null' <<< "$HYDRA_CONTROL" >/dev/null; then
            "''${KCTL[@]}" get hpa -o wide
          fi
          echo "=== Configured slots (including inactive claimants) ==="
          jq '. as $f | [.slots | to_entries[] | .key as $name | {name:$name, pool:$f.poolFor[$name],
            claimant:.value.claimant, warm:($f.baseline | index($name) != null)}]' <<< "$INVENTORY"
          echo "=== Worker Pod UIDs (for replan-lost) ==="
          "''${KCTL[@]}" get pods -l hydra.io/autoscale=true -o 'custom-columns=NAME:.metadata.name,WORKER:.metadata.labels.hydra\.io/worker,CLAIMANT:.metadata.labels.hydra\.io/claimant,PHASE:.status.phase,NODE:.spec.nodeName,UID:.metadata.uid'
          PF_PID=""
          if [[ -z "$BASE_URL" ]]; then
            "''${KCTL[@]}" port-forward service/gateway "$PORT:8080" >/dev/null 2>&1 &
            PF_PID=$!
            trap '[[ -n "$PF_PID" ]] && kill "$PF_PID" 2>/dev/null || true' EXIT
            BASE_URL="http://127.0.0.1:$PORT"
            sleep 2
          fi
          echo "=== Gateway /api/v1/ready ==="
          curl -fsS "''${BASE_URL%/}/api/v1/ready" | jq .
          ;;

        smoke)
          IMAGE=""; SIGNING_KEY=""; PORT=18080; BASE_URL=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --signing-key) SIGNING_KEY=$2; shift 2 ;;
              --image)
                check_digest "$2" "--image"
                [[ -z $IMAGE ]] || { echo 'Expected at most one --image.' >&2; exit 1; }
                IMAGE=$2; shift 2 ;;
              --port) PORT=$2; shift 2 ;;
              --url) BASE_URL=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          [[ -r "$SIGNING_KEY" ]] || { echo "Missing readable --signing-key" >&2; exit 1; }
          # Both forms submit real work. Verify the key and original installation
          # before either trigger, even if no cold recovery has been requested.
          PUB=$(nix --extra-experimental-features nix-command key convert-secret-to-public < "$SIGNING_KEY")
          RECOVERY_INPUTS=$(python3 ${smoke}/smoke.py submission-inputs "$STATE_DIR" "$PUB" <<< "$SETTINGS")
          HYDRA_RECEIPTS="$RECOVERY_INPUTS" nix_eval '
            let r = builtins.fromJSON (builtins.getEnv "HYDRA_RECEIPTS");
            in if r.fingerprint == f.installationFingerprint {
              receiptA = r.a; receiptB = r.b; authorities = r.authorities or null;
            } then true
               else throw "Saved installation fingerprint mismatch"' >/dev/null
          "''${KCTL[@]}" get deployments -l hydra.io/autoscale=true -o json | jq -e \
            --argjson f "$INVENTORY" --argjson saved "$RECOVERY_INPUTS" '
            $saved.a.managedWarmQueue as $q |
            ($saved.pins | keys) == ($f.slots | keys) and
            (.items | map(.metadata.name) | sort) == ($f.slots | keys) and
            all(.items[]; .metadata.name as $name |
              .metadata.deletionTimestamp == null and .metadata.uid == $saved.pins[$name] and
              .metadata.annotations["hydra.io/history"] == $q.wireHistory and
              .metadata.annotations["hydra.io/scope"] == $q.scope and
              .metadata.labels["hydra.io/claimant"] == $f.slots[$name].claimant and
              .spec.template.spec.nodeSelector["hydra.io/builder"] == $f.poolFor[$name] and
              .spec.replicas == (if $f.baseline | index($name) then 1 else 0 end) and
              (.status.readyReplicas // 0) == .spec.replicas)' >/dev/null || {
                echo 'Workers are not at the configured idle baseline or differ from saved identities.' >&2; exit 1; }
          kubectl --context "$CONTEXT" get nodes -l hydra.io/builder -o json | jq -e --argjson cfg "$SETTINGS" '
            [.items[].metadata.labels["hydra.io/builder"]] as $nodes |
            all($cfg.worker_capacity | to_entries[]; .key as $p |
              ([$nodes[] | select(. == $p)] | length) == ([.value.min_size, (.value.warm_workers // 0)] | max))' >/dev/null || {
                echo 'Builder nodes are not at the configured idle baseline.' >&2; exit 1; }
          PF_PID=""
          if [[ -z "$BASE_URL" ]]; then
            "''${KCTL[@]}" port-forward service/gateway "$PORT:8080" >/dev/null 2>&1 &
            PF_PID=$!
            trap '[[ -n "$PF_PID" ]] && kill "$PF_PID" 2>/dev/null || true' EXIT
            BASE_URL="http://127.0.0.1:$PORT"
          fi
          BASE_URL="''${BASE_URL%/}"
          for _ in $(seq 1 30); do
            if curl -fsS "$BASE_URL/api/v1/ready" | jq -e '.ready == true' >/dev/null 2>&1; then break; fi
            sleep 2
          done
          curl -fsS "$BASE_URL/api/v1/ready" | jq -e '.ready == true' >/dev/null

          # Do not submit fresh work through a mixed or legacy rollout.
          # As with the other preflights the operator owns the endpoint
          # binding and excludes concurrent changes to the deployment.
          "''${KCTL[@]}" get pods -l app.kubernetes.io/name=gateway -o json | jq -e '
            (.items | type == "array") and
            all(.items[]; .metadata.annotations["hydra.io/registration"] == "registration-v2") and
            any(.items[]; .metadata.deletionTimestamp == null and
              any(.status.conditions[]?; .type == "Ready" and .status == "True"))' >/dev/null || {
                echo 'Expected ready registration-v2 gateways before submitting a burst.' >&2; exit 1; }
          runs=$(python3 ${smoke}/smoke.py burst "$BASE_URL")
          echo "$runs" | jq .
          mapfile -t OUTPUTS < <(jq -er '.[].path' <<< "$runs")
          [[ ''${#OUTPUTS[@]} == 2 ]] || { echo "Expected outputs from both builds." >&2; exit 1; }
          nix --extra-experimental-features nix-command store verify \
            --recursive \
            --store "s3://$BUCKET?region=$REGION" \
            --option trusted-public-keys "$PUB" \
            --option narinfo-cache-positive-ttl 0 --option narinfo-cache-negative-ttl 0 \
            --sigs-needed 1 -- "''${OUTPUTS[@]}"
          if [[ -n $IMAGE ]]; then
            jq -r '.[] | [.lane,.triggerId,.path] | @tsv' <<< "$runs" | while IFS=$'\t' read -r lane tid path; do
              recover_cache "$lane" "$tid" "$path" </dev/null
            done | jq -ces '
              # Validated published-HISTORY-REQUEST-GENERATION-ASSIGNMENT.
              # Never round a UInt64 through a JSON number or mistake a
              # different attempt on the same request for a second build.
              if length == 2 and (map(.reference | fromjson | .key | split("-")[2]) | unique | length) == 2
              then .[] else error("Expected recovery of two distinct managed requests") end'
          fi
          echo "Builds succeeded, S3 signatures verified, and exact replay confirmed."
          ;;

        inspect-assignment)
          LANE=""; TID=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --lane) LANE=$2; shift 2 ;;
              --trigger-id) TID=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          [[ "$LANE" == "a" || "$LANE" == "b" ]] && [[ -n "$TID" ]] || usage
          POD=$(coordinator_pod); [[ -n "$POD" ]] || { echo "No Ready coordinator Pod." >&2; exit 1; }
          inspect_assignment inspect
          ;;

        replan-unused|replan-quiesced)
          LANE=""; TID=""; CLAIMANT=""; FALLBACK=""; UID_VAL=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --lane) LANE=$2; shift 2 ;;
              --trigger-id) TID=$2; shift 2 ;;
              --claimant) CLAIMANT=$2; shift 2 ;;
              --fallback) [[ -n "$2" && -z "$FALLBACK" ]] || usage; FALLBACK=$2; shift 2 ;;
              --vanished-pod-uid) [[ "$CMD" == replan-quiesced && -n "$2" && -z "$UID_VAL" ]] || usage; UID_VAL=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          [[ "$LANE" == "a" || "$LANE" == "b" ]] && [[ -n "$TID" && -n "$CLAIMANT" ]] || usage
          check_claimants
          POD=$(coordinator_pod); [[ -n "$POD" ]] || { echo "No Ready coordinator Pod." >&2; exit 1; }
          if [[ "$CMD" == replan-quiesced ]]; then
            [[ -n "$FALLBACK" ]] || usage
            args=(/bin/hydra-replan-quiesced-v2 "/run/hydra/config/lane-$LANE-schedule.json" "$TID" "$CLAIMANT" "$FALLBACK")
            # Local comparison with a previously recorded termination only.
            run_retirement quiesced "$UID_VAL"
            exit 0
          fi
          echo 'Only an unclaimed launch is eligible. Use inspect-assignment for read-only observations.' >&2
          # Deliberately absent on old images, where the same unflagged
          # scheduler command could fence a concurrent launch.
          args=(/bin/hydra-replan-unused-v2 "/run/hydra/config/lane-$LANE-schedule.json" "$TID" "$CLAIMANT")
          if [[ -n "$FALLBACK" ]]; then args+=("$FALLBACK"); fi
          # The writer preserves claimed launches unconditionally. Keep
          # replacement conditional too if the user specified a fallback.
          if [[ -n "$FALLBACK" ]]; then args+=(--require-replacement); fi
          run_retirement unused
          ;;

        replan-lost)
          LANE=""; TID=""; CLAIMANT=""; UID_VAL=""; FALLBACK=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --lane) LANE=$2; shift 2 ;;
              --trigger-id) TID=$2; shift 2 ;;
              --claimant) CLAIMANT=$2; shift 2 ;;
              --vanished-pod-uid) [[ -n "$2" && -z "$UID_VAL" ]] || usage; UID_VAL=$2; shift 2 ;;
              --fallback) [[ -n "$2" && -z "$FALLBACK" ]] || usage; FALLBACK=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          [[ "$LANE" == "a" || "$LANE" == "b" ]] && [[ -n "$TID" && -n "$CLAIMANT" && -n "$UID_VAL" ]] || usage
          check_claimants
          POD=$(coordinator_pod); [[ -n "$POD" ]] || { echo "No Ready coordinator Pod." >&2; exit 1; }
          args=(/bin/hydra-replan-lost-v2 "/run/hydra/config/lane-$LANE-schedule.json" "$TID" "$CLAIMANT" "$UID_VAL")
          if [[ -n "$FALLBACK" ]]; then args+=("$FALLBACK"); fi
          run_retirement lost "$UID_VAL"
          ;;

        recover-cache)
          IMAGE=""; LANE=""; TID=""; PUB=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --image) IMAGE=$2; shift 2 ;;
              --lane) LANE=$2; shift 2 ;;
              --trigger-id) TID=$2; shift 2 ;;
              --signing-public-key) PUB=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          [[ "$LANE" == "a" || "$LANE" == "b" ]] && [[ -n "$TID" && -n "$PUB" ]] || usage
          check_digest "$IMAGE" "--image"
          prepare_recovery
          recover_cache "$LANE" "$TID"
          ;;

        *) usage ;;
      esac
    '';
  };

  deployEc2 = pkgs.writeShellApplication {
    name = "hydra-deploy-ec2";
    runtimeInputs = with pkgs; [
      awscli2
      coreutils
      curl
      gnutar
      jq
      nix
      openssh
      openssl
      opentofu
      postgresql
      ssm-session-manager-plugin
    ];
    text = ''
      umask 077

      usage() {
        cat >&2 <<'USAGE'
      Usage: nix run .#deploy-ec2 -- {nixos-ha|managed-ec2} COMMAND [ARGS...]
      Commands:
        inventory FILE   validate a grouped deployment JSON file without installing
        fleet FILE STATE ACTION [HOST]    distributed EC2, see docs/ec2.md
        static FILE STATE ACTION [--controller NAME] [--worker NAME] [--invocation ID]   experimental grouped operator on already booted roles
        fetch
        ssh HOST [COMMAND...]
        tunnel HOST LOCAL_PORT DESTINATION REMOTE_PORT
        credentials
        install HOST
        rds-bootstrap [LOCAL_PORT]
        smoke [--port 8443]
        cache-verify PATH...
      USAGE
        exit 2
      }

      [[ $# -ge 2 ]] || usage
      PROFILE=$1; CMD=$2; shift 2
      case "$PROFILE" in
        nixos-ha|managed-ec2) ;;
        *) usage ;;
      esac

      TF_DIR="examples/$PROFILE"
      [[ -f "$TF_DIR/main.tf" ]] || { echo "Run from the repository root." >&2; exit 1; }
      local_dir=".aws-local/$PROFILE"
      settings="$PWD/$local_dir/deployment.json"
      ssh_config="$local_dir/ssh.conf"
      export HYDRA_SETTINGS="$settings"

      if [[ "$CMD" == "fleet" ]]; then
        [[ $# -ge 3 && $# -le 4 ]] || usage
        HYDRA_SETTINGS=$(realpath "$1")
        "$0" "$PROFILE" inventory "$1" | ${pkgs.lib.getExe fleetOperator} "''${@:2}"
        exit 0
      fi
      if [[ "$CMD" == "static" ]]; then
        [[ $# -ge 3 && $# -le 9 ]] || usage
        "$0" "$PROFILE" inventory "$1" | ${pkgs.lib.getExe staticOperator} "''${@:2}"
        exit 0
      fi
      if [[ "$CMD" == "inventory" ]]; then
        [[ $# == 1 ]] || usage
        jq -e --arg p "$PROFILE" '.profile == $p' "$1" >/dev/null
        # shellcheck disable=SC2016
        HYDRA_SETTINGS=$(realpath "$1") nix --extra-experimental-features 'nix-command flakes' eval --impure --json --expr '
          let deployment = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_SETTINGS"));
          in ((builtins.getFlake "${source}").lib.mkStaticEc2 deployment).summary
        '
        exit 0
      fi

      check_fixed() {
        jq -e --arg p "$PROFILE" '.profile == $p and (has("static_fleet") or has("shared_evaluation") | not) and
          .execution == .nodes.execution.ip and .nodes.execution.role == "execution"' "$1" >/dev/null || {
          echo "Expected a fixed $PROFILE deployment. Grouped plans require fleet FILE STATE ACTION, not the fixed installer." >&2
          return 1
        }
      }
      if [[ "$CMD" == "fetch" ]]; then
        mkdir -p "$local_dir"
        tofu -chdir="$TF_DIR" output -json deployment > "$settings.new"
        check_fixed "$settings.new"
        mv "$settings.new" "$settings"
        {
          printf 'Host %s\n' "$(jq -r '.nodes[].instance_id' "$settings" | paste -sd ' ')"
          printf '  User root\n  ServerAliveInterval 30\n'
          printf '  ProxyCommand aws --region %s ssm start-session --target %%h --document-name AWS-StartSSHSession --parameters portNumber=%%p\n' \
            "$(jq -r .region "$settings")"
        } > "$ssh_config"
        exit 0
      fi

      test -s "$settings"
      check_fixed "$settings"
      region=$(jq -r .region "$settings")
      writer=$(jq -r .writer "$settings")
      export AWS_REGION="$region"
      export NIX_SSHOPTS="-F $ssh_config"
      cache_key="$local_dir/cache-signing-key"

      host_id() { jq -er --arg host "$1" '.nodes[$host].instance_id' "$settings"; }
      connect() { local h; h=$(host_id "$1"); shift; ssh -F "$ssh_config" "$h" "$@"; }
      gen_pw() { [[ -s "$1" ]] || (set -o noclobber; openssl rand -hex 32 > "$1"); }

      case "$CMD" in
        ssh)
          [[ $# -ge 1 ]] || usage
          h=$1; shift
          connect "$h" "$@"
          ;;
        tunnel)
          [[ $# -eq 4 ]] || usage
          ssh -F "$ssh_config" -o ExitOnForwardFailure=yes -N -L "127.0.0.1:$2:$3:$4" "$(host_id "$1")"
          ;;
        credentials)
          if [[ ! -s "$cache_key" ]]; then
            [[ ! -e "$cache_key" && ! -e "$cache_key.pub" ]] || { echo "Restore original cache signing key first." >&2; exit 1; }
            nix --extra-experimental-features nix-command key generate-secret \
              --key-name "$(jq -er .name "$settings")-cache-1" > "$cache_key"
          fi
          nix --extra-experimental-features nix-command key convert-secret-to-public < "$cache_key" > "$cache_key.pub"
          gen_pw "$local_dir/app-password"
          if [[ "$PROFILE" == "nixos-ha" ]]; then
            gen_pw "$local_dir/admin"
            gen_pw "$local_dir/replication"
            if [[ ! -s "$local_dir/server.crt" ]]; then
              openssl req -new -x509 -newkey rsa:3072 -noenc -sha256 -days 365 \
                -subj "/CN=Hydra example CA" -addext "basicConstraints=critical,CA:TRUE" \
                -addext "keyUsage=critical,keyCertSign,cRLSign" \
                -keyout "$local_dir/ca.key" -out "$local_dir/ca.pem"
              openssl req -new -newkey rsa:3072 -noenc -subj "/CN=$writer" \
                -keyout "$local_dir/server.key" -out "$local_dir/server.csr"
              printf 'subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\n' "$writer" > "$local_dir/cert-extensions"
              openssl x509 -req -in "$local_dir/server.csr" -CA "$local_dir/ca.pem" \
                -CAkey "$local_dir/ca.key" -CAcreateserial -days 365 -sha256 \
                -extfile "$local_dir/cert-extensions" -out "$local_dir/server.crt"
            fi
          elif [[ ! -s "$local_dir/ca.pem" ]]; then
            curl -fsS https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem -o "$local_dir/ca.pem.new"
            mv "$local_dir/ca.pem.new" "$local_dir/ca.pem"
          fi
          esc_pgpass() { local v=''${1//\\/\\\\}; printf '%s' "''${v//:/\\:}"; }
          printf '%s:5432:hydra:hydra:%s\n' "$writer" "$(esc_pgpass "$(cat "$local_dir/app-password")")" > "$local_dir/pgpass"
          ;;
        install)
          [[ $# -eq 1 ]] || usage
          node=$1
          host=$(host_id "$node")
          role=$(jq -er --arg host "$node" '.nodes[$host].role' "$settings")
          export HYDRA_HOST="$node"
          # shellcheck disable=SC2016
          closure=$(nix --extra-experimental-features 'nix-command flakes' build --no-link --print-out-paths --impure --expr '
            let
              flake = builtins.getFlake "${source}";
              settings = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_SETTINGS"));
              fleet = flake.lib.mkEc2Fleet settings;
            in fleet.''${builtins.getEnv "HYDRA_HOST"}.config.system.build.toplevel
          ')
          if [[ "$role" == database ]]; then
            files=(app-password admin replication server.crt server.key)
          else
            files=(ca.pem pgpass)
          fi
          [[ "$role" != execution ]] || test -s "$cache_key"
          tar -C "$local_dir" -cf - "''${files[@]}" |
            connect "$node" 'umask 077; install -d -m 0700 /var/lib/hydra-secrets; tar --no-same-owner -xf - -C /var/lib/hydra-secrets'
          if [[ "$role" == execution ]]; then
            # shellcheck disable=SC2016
            connect "$node" 'set -eu; umask 077; d=/var/lib/hydra-secrets; k=$(mktemp "$d/cache-key.XXXXXXXX"); trap "rm -f $k" EXIT; cat > "$k"; test -s "$k"; mv -- "$k" "$d/cache-signing-key"' < "$cache_key"
          fi
          nix --extra-experimental-features nix-command copy --to "ssh-ng://root@$host" "$closure"
          connect "$node" "nix-env -p /nix/var/nix/profiles/system --set '$closure' && '$closure/bin/switch-to-configuration' switch"
          ;;
        rds-bootstrap)
          [[ "$PROFILE" == "managed-ec2" ]] || { echo "Patroni provisions nixos-ha during first bootstrap." >&2; exit 2; }
          port=''${1:-15432}
          secret_arn=$(tofu -chdir="$TF_DIR" output -raw rds_admin_secret_arn)
          password=$(aws secretsmanager get-secret-value --secret-id "$secret_arn" --query SecretString --output text | jq -er .password)
          esc_pgpass() { local v=''${1//\\/\\\\}; printf '%s' "''${v//:/\\:}"; }
          passfile=$(mktemp "$local_dir/admin-passfile.XXXXXXXX")
          trap 'rm -f "$passfile"' EXIT
          printf '%s:%s:postgres:hydra_admin:%s\n' "$writer" "$port" "$(esc_pgpass "$password")" > "$passfile"
          HYDRA_APP_PASSWORD=$(cat "$local_dir/app-password") \
            PGPASSFILE="$passfile" PGHOST="$writer" PGHOSTADDR=127.0.0.1 PGPORT="$port" \
            PGSSLMODE=verify-full PGSSLROOTCERT="$PWD/$local_dir/ca.pem" PGCONNECT_TIMEOUT=5 \
            psql -X -q -v ON_ERROR_STOP=1 -U hydra_admin -d postgres -f "$TF_DIR/bootstrap-rds.sql"
          ;;
        smoke)
          port=8443
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --port) port=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          hostname=$(tofu -chdir="$TF_DIR" output -raw hydra_hostname)
          jobset="https://$hostname/api/v1/jobsets/demo/hello"
          tid="ec2-smoke-$(openssl rand -hex 8)"
          intent=$(jq -nc --arg tid "$tid" '{ triggerId: $tid, force: false }')
          fixed_get() { curl -fsS --connect-to "$hostname:443:127.0.0.1:$port" "$jobset/$1"; }
          submit() {
            curl -fsS --connect-to "$hostname:443:127.0.0.1:$port" --json "$intent" "$jobset/trigger" |
              jq -esr --argjson replay "$1" '
                if length == 1 and (.[0] | .accepted == true and .durable == true and .replayed == $replay and
                  (.runId | type == "number" and . > 0 and floor == .))
                then .[0].runId else error("EC2 smoke: expected a durable registration") end'
          }
          # Another trigger can become .latest before our first read. Pin
          # the epoch before replay and check the same pair afterwards.
          run_epoch() {
            fixed_get runs | jq -esr --arg id "$1" '
              if length == 1 and (.[0] | .project == "demo" and .name == "hello")
              then [.[0].runs[] | select((.id | type == "number") and (.id | tostring) == $id)] else [] end |
              if length == 1 and (.[0].epoch | type == "string" and test("^2[0-9]{1,39}$"))
              then .[0].epoch else error("EC2 smoke: missing or ambiguous historical handle") end'
          }
          run_id=$(submit false)
          epoch=$(run_epoch "$run_id")
          replay=$(submit true)
          replay_epoch=$(run_epoch "$replay")
          [[ $replay == "$run_id" && $replay_epoch == "$epoch" ]] || {
            echo 'EC2 smoke: replay changed the historical handle' >&2; exit 1; }
          out_path=""
          for _ in $(seq 1 180); do
            out_path=$(fixed_get "runs/$epoch/$run_id" | jq -esr --arg epoch "$epoch" --arg id "$run_id" '
              {name:["greeting"],output:"out"} as $s |
              if length != 1 or (.[0] | .project != "demo" or .name != "hello" or .epoch != $epoch or
                (.run.id | type != "number" or tostring != $id) or .selections != [$s])
              then error("EC2 smoke: different historical run") else .[0].run end |
              if any(.status, .evaluation.status, .builds[].status; . == "failed" or . == "cancelled")
              then error("EC2 smoke: evaluation or build failed")
              elif .status != "succeeded" then ""
              elif .evaluation.status == "succeeded" and (.builds | length) == 1 and
                (.builds[0] | .selection == $s and .status == "succeeded" and
                  (.reportedPath | type == "string" and test("^/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-[^/[:space:]]+$")))
              then .builds[0].reportedPath else error("EC2 smoke: inconsistent successful result") end')
            [[ -z "$out_path" ]] || break
            sleep 2
          done
          [[ -n "$out_path" ]] || { echo "EC2 smoke build did not succeed before timeout." >&2; exit 1; }
          bucket=$(jq -er .cache_bucket "$settings")
          nix --extra-experimental-features nix-command store verify \
            --store "s3://$bucket?region=$region" --option trusted-public-keys "$(cat "$cache_key.pub")" \
            --option narinfo-cache-positive-ttl 0 --option narinfo-cache-negative-ttl 0 \
            --recursive --no-contents --sigs-needed 1 -- "$out_path"
          echo "EC2 smoke passed: $out_path verified in s3://$bucket."
          ;;
        cache-verify)
          (( $# > 0 )) || { echo "Supply at least one output path." >&2; exit 2; }
          bucket=$(jq -er .cache_bucket "$settings")
          nix --extra-experimental-features nix-command store verify \
            --store "s3://$bucket?region=$region" --option trusted-public-keys "$(cat "$cache_key.pub")" \
            --option narinfo-cache-positive-ttl 0 --option narinfo-cache-negative-ttl 0 \
            --recursive --no-contents --sigs-needed 1 -- "$@"
          ;;
        *) usage ;;
      esac
    '';
  };

  testTerraform = pkgs.writeShellApplication {
    name = "hydra-test-terraform";
    runtimeInputs = with pkgs; [
      coreutils
      haproxy
      jq
      nix
      opentofu
      tflint
    ];
    text = ''
      cache_dir="''${TF_PLUGIN_CACHE_DIR:-$PWD/.aws-local/tf-plugin-cache}"
      mkdir -p "$cache_dir"
      export TF_PLUGIN_CACHE_DIR="$cache_dir"
      export TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE=true

      scratch=$(mktemp -d)
      trap 'rm -rf "$scratch"' EXIT
      for dir in examples/nixos-ha examples/managed-ec2 examples/eks-fleet modules/terraform/nixos-ec2; do
        echo "=== $dir ==="
        tofu -chdir="$dir" init -backend=false -input=false -upgrade=false
        tofu -chdir="$dir" validate
        if [[ $dir == examples/nixos-ha || $dir == examples/managed-ec2 ]]; then
          if ! tofu -chdir="$dir" test -json -verbose > "$scratch/plan"; then
            jq -r 'select(.type == "diagnostic" or .type == "test_run") | .["@message"], (.diagnostic.detail // empty)' "$scratch/plan" >&2
            exit 1
          fi
          jq -r 'select(.type == "test_summary") | .["@message"]' "$scratch/plan"
          jq -s 'map(select(.test_plan and (.["@testrun"] | startswith("static_"))) |
            {key: .["@testrun"], value: .test_plan.output_changes.deployment.after}) | from_entries' "$scratch/plan" > "$scratch/inventories"
          # shellcheck disable=SC2016
          HYDRA_PLANS="$scratch/inventories" nix --extra-experimental-features 'nix-command flakes' eval --impure --json --expr '
            import ${source}/tests/ec2/plan.nix {
              inherit ((builtins.getFlake "${source}").lib) mkStaticEc2;
              plans = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_PLANS"));
            }
          ' > "$scratch/checked"
          jq -e 'def systems($n): length == $n
              and all(.[]; test("^/nix/store/[a-z0-9]{32}-nixos-system-.*[.]drv$"))
              and ([.[]] | unique | length) == $n;
            (if .summary.profile == "nixos-ha" then 12 else 9 end) as $n |
            (.systems | systems($n)) and (.compact | systems($n - 1))
            and ((.systems | keys) - (.compact | keys) == ["control3"])' "$scratch/checked" >/dev/null
          jq -r '.proxies.worker' "$scratch/checked" > "$scratch/worker.cfg"
          haproxy -c -f "$scratch/worker.cfg"
          grep -Fq 'bind 127.0.0.1:18081' "$scratch/worker.cfg"
          jq -r '.proxies.control' "$scratch/checked" > "$scratch/control.cfg"
          haproxy -c -f "$scratch/control.cfg"
          for port in 20060 20061; do grep -Fq "bind 127.0.0.1:$port" "$scratch/control.cfg"; done
          if [[ $dir == examples/nixos-ha ]]; then
            for cfg in "$scratch/control.cfg" "$scratch/worker.cfg"; do
              grep -Fq 'bind 127.0.0.1:5432' "$cfg"
              grep -Fq 'option httpchk GET /primary' "$cfg"
              [[ $(grep -Fc 'check port 8008' "$cfg") == 3 ]]
            done
          elif grep -q registry_writer "$scratch/worker.cfg"; then
            exit 1
          fi
          # Run the packaged operator in an isolated directory. Neither
          # inventory nor a rejected fixed install may touch real state.
          (
            profile=''${dir#examples/}
            cd "$scratch"
            mkdir -p "$dir" ".aws-local/$profile"
            touch "$dir/main.tf"
            jq '.deployment' checked > ".aws-local/$profile/deployment.json"
            operator=${pkgs.lib.getExe deployEc2}
            "$operator" "$profile" inventory ".aws-local/$profile/deployment.json" > rendered
            jq -e --slurpfile result rendered '.summary == $result[0]' checked >/dev/null
            # Pass the packaged static entry point the *same* inventory.
            # Missing host trust must fail before any network operation.
            mkdir -m 700 "state-$profile"
            install -m 600 /dev/null "state-$profile/identity"
            printf '%s\n' 'not-in-inventory ssh-ed25519 synthetic' > "state-$profile/known_hosts"
            chmod 600 "state-$profile/known_hosts"
            if "$operator" "$profile" static ".aws-local/$profile/deployment.json" "state-$profile" verify 2>error; then exit 1; fi
            grep -Fq 'invalid SSH host pins' error
            # Full argument list must reach the very same trust guard.
            if "$operator" "$profile" static ".aws-local/$profile/deployment.json" "state-$profile" \
                register-initial --controller control1 --worker worker1 --invocation aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 2>error; then exit 1; fi
            grep -Fq 'invalid SSH host pins' error
            if "$operator" "$profile" credentials 2>error; then exit 1; fi
            grep -q 'Grouped plans require fleet' error
            if "$operator" "$profile" fleet ".aws-local/$profile/deployment.json" "state-$profile" install control1 2>error; then exit 1; fi
            grep -Fq 'invalid SSH host pins' error
            mkdir -m 700 "new-$profile"
            "$operator" "$profile" fleet ".aws-local/$profile/deployment.json" "new-$profile" credentials
            test -s "new-$profile/inputs/artifacts"
            if "$operator" "$profile" fleet ".aws-local/$profile/deployment.json" "new-$profile" credentials 2>error; then exit 1; fi
            grep -Fq 'empty operator state' error
            test ! -e ".aws-local/$profile/cache-signing-key"
            echo "$profile: both grouped inventories, negative binding checks and fixed installer guard passed"
          )
        else
          tofu -chdir="$dir" test
        fi
      done
      echo "=== tflint ==="
      tflint --recursive --config "$PWD/.tflint.hcl"
    '';
  };
in
{
  inherit
    deployEksFleet
    deployEc2
    testTerraform
    staticOperator
    fleetOperator
    smoke
    ;
}
