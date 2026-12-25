# Run the actual fixed installer with a newer concurrent run and no AWS.
set -euo pipefail
operator=$1
export epoch=2340282366920938463463374607431768211455
tofu() {
  [[ $* == "-chdir=examples/$profile output -raw hydra_hostname" ]] || return 1
  echo fixed.invalid
}
curl() {
  [[ $1 == -fsS && $2 == --connect-to && $3 == fixed.invalid:443:127.0.0.1:8443 ]] || return 1
  shift 3
  local jobset=https://fixed.invalid/api/v1/jobsets/demo/hello
  case ${!#} in
    "$jobset/trigger")
      [[ $1 == --json && $# == 3 ]] || return 1
      if [[ -s intent ]]; then
        [[ $(<intent) == "$2" ]] || return 1
        touch replayed
        echo '{"accepted":true,"durable":true,"replayed":true,"runId":41}'
      else
        printf '%s' "$2" >intent
        jq -nc --arg fault "$fault" '{accepted:true,durable:($fault!="volatile"),replayed:false,runId:41}'
      fi ;;
    "$jobset/runs")
      if [[ $fault == replay-epoch && -e replayed ]]; then epoch=223; fi
      jq -nc --arg epoch "$epoch" --arg fault "$fault" '
        {project:"demo",name:"hello",runs:[{id:41,epoch:$epoch},{id:42,epoch:"222"}]} |
        if $fault=="ambiguous" then .runs += [{id:41,epoch:"222"}] else . end' ;;
    "$jobset/runs/$epoch/41")
      jq -nc --arg epoch "$epoch" --arg fault "$fault" '
        {name:["greeting"],output:"out"} as $s |
        {project:"demo", name:"hello", epoch:$epoch, selections:[$s],run:{id:41,status:"succeeded",
          evaluation:{status:"succeeded"},builds:[{selection:$s,status:"succeeded",reportedPath:("/nix/store/"+("0"*32)+"-greeting")}]}} |
        if $fault=="switched" then .epoch="222" elif $fault=="wrong-id" then .run.id=42
        elif $fault=="selection" then .run.builds[0].selection.output="doc" else . end' ;;
    *) echo "Unexpected gateway request" >&2; return 1 ;;
  esac
}
nix() {
  [[ $* == *'store verify --store s3://bucket?region=local '* && $* == *'--recursive --no-contents --sigs-needed 1 -- /nix/store/00000000000000000000000000000000-greeting' ]] || return 1
  touch verified
}
export -f tofu curl nix
export profile fault
for profile in managed-ec2 nixos-ha; do
  state=.aws-local/$profile
  mkdir -p "examples/$profile" "$state"
  touch "examples/$profile/main.tf"
  echo fixture >"$state/cache-signing-key.pub"
  jq -nc --arg p "$profile" '{profile:$p,execution:"builder",nodes:{execution:{role:"execution",ip:"builder"}},
    region:"local",writer:"db",cache_bucket:"bucket"}' >"$state/deployment.json"
  for fault in volatile ambiguous replay-epoch switched wrong-id selection none; do
    rm -f verified intent replayed
    if "$operator" "$profile" smoke >result 2>error; then
      [[ $fault == none && -f verified ]] || exit 1
      grep -q 'EC2 smoke passed' result
    else
      [[ $fault != none && ! -f verified ]] || { cat error >&2; exit 1; }
      grep -q 'EC2 smoke:' error
    fi
  done
  jq '.shared_evaluation=true' "$state/deployment.json" > "$state/shared"
  mv "$state/shared" "$state/deployment.json"
  rm -f intent
  if "$operator" "$profile" smoke >result 2>error; then exit 1; fi
  grep -q "Expected a fixed $profile deployment" error
  [[ ! -f intent ]]
  echo "$profile: exact run 41 behind 42, six misleading receipts or reads refused"
done
