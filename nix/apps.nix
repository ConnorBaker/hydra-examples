{ pkgs }:
let
  deployEksFleet = pkgs.writeShellApplication {
    name = "hydra-deploy-eks-fleet";
    runtimeInputs = with pkgs; [
      awscli2
      coreutils
      curl
      gawk
      jq
      kubectl
      kubernetes-helm
      nix
      openssl
      opentofu
      skopeo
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
        rds-bootstrap --image DIGEST
        install --image DIGEST --worker-image DIGEST --signing-key PATH
                [--staging-cache-url URL --staging-public-key KEY [--staging-netrc PATH] [--staging-ca PATH]]
        status [--port 18080] [--url HTTPS_URL]
        smoke --signing-key PATH [--port 18080] [--url HTTPS_URL]
        replan-unused --lane {a|b} --trigger-id ID --claimant C [--fallback C]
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
      jq -e '.writer and .rds_admin_secret_arn and .vpc_cidr and .worker_capacity["worker-a"] and .worker_capacity["worker-b"]' <<< "$SETTINGS" >/dev/null \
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

      nix_eval() {
        nix --extra-experimental-features 'nix-command flakes' eval --impure --json \
          --expr "let f = (builtins.getFlake (toString ./.)).lib.eksFleet; in $1"
      }

      nix_eval_raw() {
        nix --extra-experimental-features 'nix-command flakes' eval --impure --raw \
          --expr "let f = (builtins.getFlake (toString ./.)).lib.eksFleet; in $1"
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

      ensure_db_passwords() {
        for role in control worker eval-a eval-b; do
          if [[ ! -s "$STATE_DIR/db-password-$role" ]]; then
            (set -o noclobber; openssl rand -hex 32 > "$STATE_DIR/db-password-$role")
          fi
        done
      }

      create_once_secret() {
        local name=$1; shift
        if "''${KCTL[@]}" get secret "$name" >/dev/null 2>&1; then return; fi
        "''${KCTL[@]}" create secret generic "$name" "$@" --dry-run=client -o json \
          | jq '.immutable = true' | "''${KCTL[@]}" create -f -
      }

      run_helper() {
        local name=$1 image=$2 sa=$3 root=$4 mode=$5 pg_sec=$6; shift 6
        local sec='{"runAsNonRoot":true,"runAsUser":1000,"runAsGroup":1000,"fsGroup":1000,"seccompProfile":{"type":"RuntimeDefault"}}'
        local csec='{"readOnlyRootFilesystem":true,"allowPrivilegeEscalation":false,"capabilities":{"drop":["ALL"]}}'
        if [[ "$root" == "root" ]]; then
          sec='{"runAsUser":0}'
          csec='{"readOnlyRootFilesystem":false}'
        fi
        local with_stdin=true
        if [[ "$mode" == "nostdin" ]]; then with_stdin=false; fi
        local ov
        ov=$(jq -n --arg n "$name" --arg img "$image" --arg sa "$sa" --arg pgsec "$pg_sec" --argjson sec "$sec" --argjson csec "$csec" --argjson si "$with_stdin" --argjson args "$(printf '%s\n' "$@" | jq -R . | jq -s .)" '
          { spec: ({
              automountServiceAccountToken: false,
              securityContext: $sec,
              containers: [{
                name: $n, image: $img, args: $args, stdin: $si, stdinOnce: $si,
                securityContext: $csec,
                volumeMounts: [
                  { name: "tmp", mountPath: "/tmp" },
                  { name: "pg", mountPath: "/run/hydra/postgres", readOnly: true }
                ]
              }],
              volumes: [
                { name: "tmp", emptyDir: {} },
                { name: "pg", secret: { secretName: $pgsec, defaultMode: 288 } }
              ]
            } + (if $sa != "" then { serviceAccountName: $sa } else {} end)) }')
        "''${KCTL[@]}" delete pod "$name" --ignore-not-found >/dev/null 2>&1 || true
        if [[ "$mode" == "nostdin" ]]; then
          "''${KCTL[@]}" run "$name" --restart=Never "--image=$image" "--overrides=$ov" >/dev/null
          local phase=""
          for _ in $(seq 1 300); do
            phase=$("''${KCTL[@]}" get pod "$name" -o jsonpath='{.status.phase}' 2>/dev/null || true)
            if [[ "$phase" == "Succeeded" || "$phase" == "Failed" ]]; then break; fi
            sleep 1
          done
          if [[ "$phase" != "Succeeded" && "$phase" != "Failed" ]]; then
            "''${KCTL[@]}" describe pod "$name" >&2 || true
            "''${KCTL[@]}" logs "$name" >&2 || true
            "''${KCTL[@]}" delete pod "$name" --ignore-not-found >/dev/null 2>&1 || true
            echo "Helper pod $name timed out in phase: ''${phase:-unknown}" >&2
            return 1
          fi
          "''${KCTL[@]}" logs "$name" || true
          "''${KCTL[@]}" delete pod "$name" --ignore-not-found >/dev/null 2>&1 || true
          [[ "$phase" == "Succeeded" ]]
        else
          "''${KCTL[@]}" run "$name" --rm -i --quiet --restart=Never "--image=$image" "--overrides=$ov"
        fi
      }

      coordinator_pod() {
        "''${KCTL[@]}" get pods -l app.kubernetes.io/name=coordinator -o json \
          | jq -r '([.items[] | select((.status.conditions // []) | any(.type == "Ready" and .status == "True")) | .metadata.name][0]) // ""'
      }

      case "$CMD" in
        rds-bootstrap)
          IMAGE=""
          while [[ $# -gt 0 ]]; do
            case "$1" in --image) IMAGE=$2; shift 2 ;; *) usage ;; esac
          done
          check_digest "$IMAGE" "--image"
          ensure_ca; ensure_db_passwords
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
          "''${KCTL[@]}" create secret generic "$TMP_SECRET" \
            "--from-file=pgpass=$tmp/pgpass" "--from-file=ca.pem=$STATE_DIR/ca.pem" \
            "--from-file=control-pw=$STATE_DIR/db-password-control" \
            "--from-file=worker-pw=$STATE_DIR/db-password-worker" \
            "--from-file=eval-a-pw=$STATE_DIR/db-password-eval-a" \
            "--from-file=eval-b-pw=$STATE_DIR/db-password-eval-b" \
            --dry-run=client -o yaml | "''${KCTL[@]}" apply -f - >/dev/null
          ov=$(jq -n --arg img "$IMAGE" --arg host "$WRITER" --arg sec "$TMP_SECRET" '
            { spec: {
                automountServiceAccountToken: false,
                securityContext: { runAsNonRoot: true, runAsUser: 1000, runAsGroup: 1000, fsGroup: 1000 },
                containers: [{
                  name: "bootstrap", image: $img, stdin: true, stdinOnce: true,
                  command: ["/bin/sh", "-ec", "cp /run/pg-secret/pgpass /tmp/pgpass && chmod 0600 /tmp/pgpass && exec /bin/psql -X -q -v ON_ERROR_STOP=1 -U hydra_admin -d postgres"],
                  env: [
                    { name: "PGHOST", value: $host },
                    { name: "PGPORT", value: "5432" },
                    { name: "PGSSLMODE", value: "verify-full" },
                    { name: "PGSSLROOTCERT", value: "/run/pg-secret/ca.pem" },
                    { name: "PGPASSFILE", value: "/tmp/pgpass" },
                    { name: "HYDRA_CONTROL_PASSWORD", valueFrom: { secretKeyRef: { name: $sec, key: "control-pw" } } },
                    { name: "HYDRA_WORKER_PASSWORD", valueFrom: { secretKeyRef: { name: $sec, key: "worker-pw" } } },
                    { name: "HYDRA_EVAL_A_PASSWORD", valueFrom: { secretKeyRef: { name: $sec, key: "eval-a-pw" } } },
                    { name: "HYDRA_EVAL_B_PASSWORD", valueFrom: { secretKeyRef: { name: $sec, key: "eval-b-pw" } } }
                  ],
                  volumeMounts: [
                    { name: "pg", mountPath: "/run/pg-secret", readOnly: true },
                    { name: "tmp", mountPath: "/tmp" }
                  ]
                }],
                volumes: [
                  { name: "pg", secret: { secretName: $sec, defaultMode: 288 } },
                  { name: "tmp", emptyDir: {} }
                ]
              } }')
          "''${KCTL[@]}" delete pod hydra-rds-bootstrap --ignore-not-found >/dev/null 2>&1 || true
          "''${KCTL[@]}" run hydra-rds-bootstrap --rm -i --quiet --restart=Never "--image=$IMAGE" "--overrides=$ov" < "$TF_DIR/bootstrap-rds.sql"
          echo "Bootstrapped least-privilege roles (hydra_control, hydra_worker, hydra_eval_a, hydra_eval_b) and all 7 PostgreSQL databases on RDS."
          ;;

        install)
          IMAGE=""; WORKER_IMAGE=""; SIGNING_KEY=""
          STAGING_URL=""; STAGING_PUB=""; STAGING_NETRC=""; STAGING_CA=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --image) IMAGE=$2; shift 2 ;;
              --worker-image) WORKER_IMAGE=$2; shift 2 ;;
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
          [[ -r "$SIGNING_KEY" ]] || { echo "Missing readable --signing-key" >&2; exit 1; }
          ensure_ca; ensure_db_passwords

          HOSTNAME=$(jq -r '.hostname // ""' <<< "$SETTINGS")
          CERT_ARN=$(jq -r '.certificate_arn // ""' <<< "$SETTINGS")
          ZONE_ID=$(jq -r '.route53_zone_id // ""' <<< "$SETTINGS")
          ALB_CIDR="null"
          if [[ -n "$HOSTNAME" && -n "$CERT_ARN" ]]; then ALB_CIDR=$(jq -n --arg c "$VPC_CIDR" '$c'); fi
          BUILTIN_STAGING=true
          if [[ -n "$STAGING_URL" ]]; then BUILTIN_STAGING=false; fi

          kubectl --context "$CONTEXT" create namespace "$NS" --dry-run=client -o yaml | kubectl --context "$CONTEXT" apply -f - >/dev/null
          tmp=$(mktemp -d)
          cleanup_install() {
            rm -rf "$tmp"
            "''${KCTL[@]}" delete secret hydra-postgres-bootstrap --ignore-not-found >/dev/null 2>&1 || true
          }
          trap cleanup_install EXIT
          PW_CTRL=$(cat "$STATE_DIR/db-password-control")
          PW_WORK=$(cat "$STATE_DIR/db-password-worker")
          PW_EA=$(cat "$STATE_DIR/db-password-eval-a")
          PW_EB=$(cat "$STATE_DIR/db-password-eval-b")
          HYDRA_PW="$PW_CTRL" nix_eval_raw "f.pgServiceConf { writer = \"$WRITER\"; user = \"hydra_control\"; password = builtins.getEnv \"HYDRA_PW\"; databases = [ \"source_a\" \"ledger_a\" \"source_b\" \"ledger_b\" \"managed\" ]; }" > "$tmp/pg-control.conf"
          HYDRA_PW="$PW_WORK" nix_eval_raw "f.pgServiceConf { writer = \"$WRITER\"; user = \"hydra_worker\"; password = builtins.getEnv \"HYDRA_PW\"; databases = [ \"managed\" ]; }" > "$tmp/pg-worker.conf"
          HYDRA_PW="$PW_EA" nix_eval_raw "f.pgServiceConf { writer = \"$WRITER\"; user = \"hydra_eval_a\"; password = builtins.getEnv \"HYDRA_PW\"; databases = [ \"journal_a\" ]; }" > "$tmp/pg-eval-a.conf"
          HYDRA_PW="$PW_EB" nix_eval_raw "f.pgServiceConf { writer = \"$WRITER\"; user = \"hydra_eval_b\"; password = builtins.getEnv \"HYDRA_PW\"; databases = [ \"journal_b\" ]; }" > "$tmp/pg-eval-b.conf"
          create_once_secret hydra-postgres-control "--from-file=pg_service.conf=$tmp/pg-control.conf" "--from-file=ca.pem=$STATE_DIR/ca.pem"
          create_once_secret hydra-postgres-worker "--from-file=pg_service.conf=$tmp/pg-worker.conf" "--from-file=ca.pem=$STATE_DIR/ca.pem"
          create_once_secret hydra-postgres-eval-a "--from-file=pg_service.conf=$tmp/pg-eval-a.conf" "--from-file=ca.pem=$STATE_DIR/ca.pem"
          create_once_secret hydra-postgres-eval-b "--from-file=pg_service.conf=$tmp/pg-eval-b.conf" "--from-file=ca.pem=$STATE_DIR/ca.pem"
          create_once_secret hydra-cache-key "--from-file=signing-key=$SIGNING_KEY"

          INPUT_SECRET="null"; INPUT_CA_SECRET="null"
          if [[ -n "$STAGING_URL" ]]; then
            [[ -n "$STAGING_PUB" ]] || { echo "Supply --staging-public-key with --staging-cache-url." >&2; exit 1; }
            ADV_CACHES='{ builder = builtins.getEnv "HYDRA_STAGING_URL"; }'
            TRUSTED_KEYS='[ (builtins.getEnv "HYDRA_STAGING_PUB") ]'
            if [[ -n "$STAGING_NETRC" ]]; then
              create_once_secret hydra-input-cache-netrc "--from-file=netrc=$STAGING_NETRC"
              INPUT_SECRET='"hydra-input-cache-netrc"'
            fi
            if [[ -n "$STAGING_CA" ]]; then
              create_once_secret hydra-input-cache-ca "--from-file=ca.crt=$STAGING_CA"
              INPUT_CA_SECRET='"hydra-input-cache-ca"'
            fi
          else
            if [[ ! -s "$STATE_DIR/staging-signing-key" ]]; then
              nix --extra-experimental-features nix-command key generate-secret --key-name "$CLUSTER-staging-1" > "$STATE_DIR/staging-signing-key"
            fi
            STAGING_PUB=$(nix --extra-experimental-features nix-command key convert-secret-to-public < "$STATE_DIR/staging-signing-key")
            create_once_secret hydra-staging-key "--from-file=signing-key=$STATE_DIR/staging-signing-key"
            ADV_CACHES='{ builder = f.stagingUrl; }'
            TRUSTED_KEYS='[ (builtins.getEnv "HYDRA_STAGING_PUB") ]'
          fi

          nix_eval "f.mkFoundation { image = \"$IMAGE\"; albVpcCidr = $ALB_CIDR; includeBuiltInStaging = $BUILTIN_STAGING; }" \
            | kubectl --context "$CONTEXT" apply -f -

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

          RECEIPTS="$STATE_DIR/fleet-receipts.json"
          if [[ ! -s "$RECEIPTS" ]]; then
            cat "$tmp/pg-control.conf" "$tmp/pg-eval-a.conf" "$tmp/pg-eval-b.conf" > "$tmp/pg-bootstrap.conf"
            "''${KCTL[@]}" create secret generic hydra-postgres-bootstrap \
              "--from-file=pg_service.conf=$tmp/pg-bootstrap.conf" "--from-file=ca.pem=$STATE_DIR/ca.pem" \
              --dry-run=client -o yaml | "''${KCTL[@]}" apply -f - >/dev/null
            SOURCES=$(run_helper hydra-fleet-sources "$IMAGE" "" nonroot nostdin hydra-postgres-control sources)
            BOOT_IN=$(HYDRA_SOURCES="$SOURCES" nix_eval '
              let s = builtins.fromJSON (builtins.getEnv "HYDRA_SOURCES"); in {
                eval_a = f.evaluatorConfig { journalService = "journal_a"; sources = s; };
                eval_b = f.evaluatorConfig { journalService = "journal_b"; sources = s; };
                setup_a = f.setupAConfig { authorityA = "PLACEHOLDER"; };
              }')
            BOOT_OUT=$(run_helper hydra-fleet-bootstrap "$IMAGE" "" nonroot stdin hydra-postgres-bootstrap bootstrap-fleet <<< "$BOOT_IN")
            FP=$(HYDRA_BOOT="$BOOT_OUT" nix_eval_raw '
              let b = builtins.fromJSON (builtins.getEnv "HYDRA_BOOT");
              in f.safetyFingerprint b.receipt_a b.receipt_b')
            ROSTER_IN=$(HYDRA_BOOT="$BOOT_OUT" HYDRA_SOURCES="$SOURCES" nix_eval '
              let b = builtins.fromJSON (builtins.getEnv "HYDRA_BOOT");
                  s = builtins.fromJSON (builtins.getEnv "HYDRA_SOURCES");
                  c = f.fleetConfigs { receiptA = b.receipt_a; receiptB = b.receipt_b; sources = s; };
              in { a = c."reconcile-a.json"; b = c."reconcile-b.json"; }')
            run_helper hydra-fleet-roster "$IMAGE" "" nonroot stdin hydra-postgres-control install-rosters <<< "$ROSTER_IN" >/dev/null
            "''${KCTL[@]}" delete secret hydra-postgres-bootstrap --ignore-not-found >/dev/null
            jq --argjson s "$SOURCES" --arg fp "$FP" '. + { sources: $s, safety_fingerprint: $fp }' <<< "$BOOT_OUT" > "$RECEIPTS"
          else
            SAVED_FP=$(jq -er .safety_fingerprint "$RECEIPTS")
            CUR_FP=$(HYDRA_RECEIPTS="$RECEIPTS" nix_eval_raw '
              let r = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_RECEIPTS"));
              in f.safetyFingerprint r.receipt_a r.receipt_b')
            [[ "$SAVED_FP" == "$CUR_FP" ]] || { echo "Saved fleet-receipts.json safety fingerprint mismatch." >&2; exit 1; }
          fi

          ZONES_JSON=$(jq -c .zones <<< "$SETTINGS")
          WARM_JSON=$(jq -c '[.worker_capacity | to_entries[] | select(.value.min_size > 0) | .key]' <<< "$SETTINGS")

          HYDRA_RECEIPTS="$RECEIPTS" HYDRA_ZONES="$ZONES_JSON" nix_eval "
            let r = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_RECEIPTS\"));
            in f.mkEvaluators {
              image = \"$IMAGE\";
              authorities = r.authorities;
              sources = r.sources;
              zones = builtins.fromJSON (builtins.getEnv \"HYDRA_ZONES\");
            }" | kubectl --context "$CONTEXT" apply -f -
          "''${KCTL[@]}" rollout status deployment/eval-a --timeout=600s
          "''${KCTL[@]}" rollout status deployment/eval-b --timeout=600s

          WORKERS_JSON=$(HYDRA_RECEIPTS="$RECEIPTS" HYDRA_WARM="$WARM_JSON" HYDRA_STAGING_URL="$STAGING_URL" HYDRA_STAGING_PUB="$STAGING_PUB" nix_eval "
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
          jq -c '.items[]' <<< "$WORKERS_JSON" | while IFS= read -r obj; do
            kind=$(jq -er .kind <<< "$obj"); name=$(jq -er .metadata.name <<< "$obj")
            if ! live=$("''${KCTL[@]}" get "$kind" "$name" -o json 2>/dev/null); then
              "''${KCTL[@]}" create -f - <<< "$obj"
            elif [[ "$kind" == "Deployment" ]]; then
              key_filter='{image:.spec.template.spec.containers[0].image,env:((.spec.template.spec.containers[0].env//[])|map(if .valueFrom?.fieldRef? then .valueFrom.fieldRef |= del(.apiVersion) else . end)|sort_by(.name)),cm:([.spec.template.spec.volumes[]|.configMap.name//empty]|sort),secrets:([.spec.template.spec.volumes[]|.secret.secretName//empty]|sort)}'
              if [[ "$(jq -cS "$key_filter" <<< "$live")" != "$(jq -cS "$key_filter" <<< "$obj")" ]]; then
                patch=$(jq -c '{spec:{template:{spec:.spec.template.spec}}}' <<< "$obj")
                "''${KCTL[@]}" patch deployment "$name" --type=merge -p "$patch" >/dev/null
              fi
            fi
          done

          UID_A=$("''${KCTL[@]}" get deployment worker-a -o jsonpath='{.metadata.uid}')
          UID_B=$("''${KCTL[@]}" get deployment worker-b -o jsonpath='{.metadata.uid}')
          HN_EXPR="null"
          if [[ -n "$HOSTNAME" ]]; then HN_EXPR="\"$HOSTNAME\""; fi
          CA_EXPR="null"
          if [[ -n "$CERT_ARN" ]]; then CA_EXPR="\"$CERT_ARN\""; fi

          HYDRA_RECEIPTS="$RECEIPTS" HYDRA_WARM="$WARM_JSON" nix_eval "
            let r = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_RECEIPTS\"));
            in f.mkControlPlane {
              image = \"$IMAGE\";
              receiptA = r.receipt_a;
              receiptB = r.receipt_b;
              sources = r.sources;
              deploymentUids = [ \"$UID_A\" \"$UID_B\" ];
              warmWorkers = builtins.fromJSON (builtins.getEnv \"HYDRA_WARM\");
              hostname = $HN_EXPR;
              certificateArn = $CA_EXPR;
              albVpcCidr = $ALB_CIDR;
            }" | kubectl --context "$CONTEXT" apply -f -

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
          echo "=== Worker Pod UIDs (for replan-lost) ==="
          "''${KCTL[@]}" get pods -l hydra.io/autoscale=true -o custom-columns=NAME:.metadata.name,WORKER:.metadata.labels.hydra\.io/worker,CLAIMANT:.metadata.labels.hydra\.io/claimant,PHASE:.status.phase,NODE:.spec.nodeName,UID:.metadata.uid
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
          SIGNING_KEY=""; PORT=18080; BASE_URL=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --signing-key) SIGNING_KEY=$2; shift 2 ;;
              --port) PORT=$2; shift 2 ;;
              --url) BASE_URL=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          [[ -r "$SIGNING_KEY" ]] || { echo "Missing readable --signing-key" >&2; exit 1; }
          mapfile -t COLD < <(jq -r '.worker_capacity | to_entries[] | select(.value.min_size == 0) | .key' <<< "$SETTINGS")
          for w in "''${COLD[@]}"; do
            [[ "$("''${KCTL[@]}" get deployment "$w" -o jsonpath='{.spec.replicas}')" == "0" ]] || { echo "$w is not at 0 replicas." >&2; exit 1; }
            [[ -z "$(kubectl --context "$CONTEXT" get nodes -l "hydra.io/builder=$w" -o name)" ]] || { echo "$w still has running nodes." >&2; exit 1; }
          done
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

          declare -A TIDS RUNS
          for lane in a b; do
            TIDS[$lane]=$(openssl rand -hex 16)
            RUNS[$lane]=$(curl -fsS --json "{\"triggerId\":\"''${TIDS[$lane]}\",\"force\":false}" "$BASE_URL/api/v1/jobsets/demo/$lane/trigger" | jq -er .runId)
          done
          OUTPUTS=()
          for lane in a b; do
            lane_ok=false
            for _ in $(seq 1 300); do
              latest=$(curl -fsS "$BASE_URL/api/v1/jobsets/demo/$lane" | jq '.jobset.latest // {}')
              rid=$(jq -r '.id // ""' <<< "$latest")
              if [[ -n "$rid" && "$rid" -gt "''${RUNS[$lane]}" ]]; then
                echo "Jobset demo/$lane received a newer trigger ($rid > ''${RUNS[$lane]})." >&2; exit 1
              fi
              if [[ "$rid" == "''${RUNS[$lane]}" ]]; then
                st=$(jq -r '.status // ""' <<< "$latest")
                [[ "$st" != "failed" ]] || { echo "Build $lane failed: $latest" >&2; exit 1; }
                if [[ "$st" == "succeeded" ]]; then
                  mapfile -t lane_outs < <(jq -er '.builds[].reportedPath' <<< "$latest")
                  OUTPUTS+=("''${lane_outs[@]}")
                  lane_ok=true
                  break
                fi
              fi
              sleep 3
            done
            [[ "$lane_ok" == "true" ]] || { echo "Build demo/$lane did not succeed before timeout." >&2; exit 1; }
          done
          [[ ''${#OUTPUTS[@]} -ge 2 ]] || { echo "Expected outputs from both builds." >&2; exit 1; }
          PUB=$(nix --extra-experimental-features nix-command key convert-secret-to-public < "$SIGNING_KEY")
          nix --extra-experimental-features nix-command store verify \
            --recursive \
            --store "s3://$BUCKET?region=$REGION" \
            --option trusted-public-keys "$PUB" \
            --option narinfo-cache-positive-ttl 0 --option narinfo-cache-negative-ttl 0 \
            --sigs-needed 1 -- "''${OUTPUTS[@]}"
          for lane in a b; do
            curl -fsS --json "{\"triggerId\":\"''${TIDS[$lane]}\",\"force\":false}" "$BASE_URL/api/v1/jobsets/demo/$lane/trigger" \
              | jq -e --argjson id "''${RUNS[$lane]}" '.runId == $id and .replayed == true' >/dev/null
          done
          echo "Builds succeeded, S3 signatures verified, and exact replay confirmed."
          ;;

        replan-unused)
          LANE=""; TID=""; CLAIMANT=""; FALLBACK=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --lane) LANE=$2; shift 2 ;;
              --trigger-id) TID=$2; shift 2 ;;
              --claimant) CLAIMANT=$2; shift 2 ;;
              --fallback) FALLBACK=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          [[ "$LANE" == "a" || "$LANE" == "b" ]] && [[ -n "$TID" && -n "$CLAIMANT" ]] || usage
          POD=$(coordinator_pod); [[ -n "$POD" ]] || { echo "No Ready coordinator Pod." >&2; exit 1; }
          args=(hydra-scheduler-postgres replan-unused-managed-warm-group "/run/hydra/config/lane-$LANE-schedule.json" "$TID" "$CLAIMANT")
          if [[ -n "$FALLBACK" ]]; then args+=("$FALLBACK"); fi
          "''${KCTL[@]}" exec "$POD" -c scheduler -- "''${args[@]}"
          ;;

        replan-lost)
          LANE=""; TID=""; CLAIMANT=""; UID_VAL=""; FALLBACK=""
          while [[ $# -gt 0 ]]; do
            case "$1" in
              --lane) LANE=$2; shift 2 ;;
              --trigger-id) TID=$2; shift 2 ;;
              --claimant) CLAIMANT=$2; shift 2 ;;
              --vanished-pod-uid) UID_VAL=$2; shift 2 ;;
              --fallback) FALLBACK=$2; shift 2 ;;
              *) usage ;;
            esac
          done
          [[ "$LANE" == "a" || "$LANE" == "b" ]] && [[ -n "$TID" && -n "$CLAIMANT" && -n "$UID_VAL" ]] || usage
          POD=$(coordinator_pod); [[ -n "$POD" ]] || { echo "No Ready coordinator Pod." >&2; exit 1; }
          args=(hydra-scheduler-postgres replan-lost-managed-warm-group "/run/hydra/config/lane-$LANE-schedule.json" "$TID" "$CLAIMANT" "$UID_VAL")
          if [[ -n "$FALLBACK" ]]; then args+=("$FALLBACK"); fi
          "''${KCTL[@]}" exec "$POD" -c scheduler -- "''${args[@]}"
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
          RECEIPTS="$STATE_DIR/fleet-receipts.json"
          [[ -r "$RECEIPTS" ]] || { echo "Run install first so $RECEIPTS exists." >&2; exit 1; }
          PROFILE=$(HYDRA_RECEIPTS="$RECEIPTS" HYDRA_PUB="$PUB" nix_eval "
            let r = builtins.fromJSON (builtins.readFile (builtins.getEnv \"HYDRA_RECEIPTS\"));
            in f.recoveryConfig {
              receipt = r.receipt_''${LANE};
              cacheBucket = \"$BUCKET\";
              region = \"$REGION\";
              trustedPublicKey = builtins.getEnv \"HYDRA_PUB\";
              directory = \"/tmp/recovery\";
            }")
          run_helper hydra-cache-recover "$IMAGE" hydra-cache-reader root stdin hydra-postgres-control recover-cache "$TID" <<< "$PROFILE"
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

      if [[ "$CMD" == "fetch" ]]; then
        mkdir -p "$local_dir"
        tofu -chdir="$TF_DIR" output -json deployment > "$settings.new"
        jq -e --arg p "$PROFILE" '.profile == $p' "$settings.new" >/dev/null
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
              flake = builtins.getFlake (toString ./.);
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
          run_id=$(curl -fsS --connect-to "$hostname:443:127.0.0.1:$port" --json "$intent" "$jobset/trigger" | jq -er .runId)
          curl -fsS --connect-to "$hostname:443:127.0.0.1:$port" --json "$intent" "$jobset/trigger" \
            | jq -e --argjson id "$run_id" '.runId == $id and .replayed == true' >/dev/null
          out_path=""
          for _ in $(seq 1 180); do
            latest=$(curl -fsS --connect-to "$hostname:443:127.0.0.1:$port" "$jobset" | jq '.jobset.latest // {}')
            if [[ "$(jq -r '.id // ""' <<< "$latest")" == "$run_id" ]]; then
              st=$(jq -r '.status // ""' <<< "$latest")
              [[ "$st" != "failed" ]] || { echo "EC2 smoke build failed: $latest" >&2; exit 1; }
              if [[ "$st" == "succeeded" ]]; then
                out_path=$(jq -er '.builds[0].reportedPath' <<< "$latest")
                break
              fi
            fi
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
      opentofu
      tflint
    ];
    text = ''
      cache_dir="''${TF_PLUGIN_CACHE_DIR:-$PWD/.aws-local/tf-plugin-cache}"
      mkdir -p "$cache_dir"
      export TF_PLUGIN_CACHE_DIR="$cache_dir"
      export TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE=true

      for dir in examples/nixos-ha examples/managed-ec2 examples/eks-fleet; do
        echo "=== $dir ==="
        tofu -chdir="$dir" init -backend=false -input=false -upgrade=false
        tofu -chdir="$dir" validate
        tofu -chdir="$dir" test
      done
      echo "=== tflint ==="
      tflint --recursive --config "$PWD/.tflint.hcl"
    '';
  };
in
{
  inherit deployEksFleet deployEc2 testTerraform;
}
