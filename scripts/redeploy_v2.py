import base64
import hashlib
import json
import pathlib
import subprocess
import time
from datetime import datetime, timezone

import requests
from genlayer_py import create_account, create_client
from genlayer_py.chains import studionet

ENDPOINT = "https://studio.genlayer.com/api"
EXPLORER_BASE = "https://explorer-studio.genlayer.com"


def _log(msg: str) -> None:
    print(msg, flush=True)


def _git_sha() -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


def _hex(tx) -> str:
    h = tx.hex() if isinstance(tx, (bytes, bytearray)) else str(tx)
    return h if h.startswith("0x") else f"0x{h}"


def _retry(fn, n: int = 6):
    last = None
    for i in range(n):
        try:
            return fn()
        except Exception as e:
            last = e
            if i < n - 1:
                time.sleep((i + 1) * 4)
                continue
            raise last


def _fees(client) -> dict:
    est = _retry(lambda: client.estimate_transaction_fees())
    return {"distribution": est["distribution"], "feeValue": est["feeValue"]}


def _wait(client, tx):
    return _retry(
        lambda: client.wait_for_transaction_receipt(
            transaction_hash=tx, wait_until="finalized", interval=3000, retries=120, full_transaction=True
        )
    )


def _deploy(client, path: pathlib.Path, args: list, label: str, records: list[dict]) -> tuple[str, dict]:
    raw = path.read_bytes()
    _log(f"Deploying {path.name} ({label})...")
    tx = _retry(lambda: client.deploy_contract(code=raw.decode("utf-8"), args=args, leader_only=False, fees=_fees(client)))
    tx_hex = _hex(tx)
    rcpt = _wait(client, tx)
    addr = rcpt.get("recipient") or rcpt.get("data", {}).get("contract_address")
    cd = rcpt.get("consensus_data") or {}
    lr = (cd.get("leader_receipt") or [{}])[0]
    if not addr or str(lr.get("execution_result")) != "SUCCESS":
        raise RuntimeError(f"Deploy failed for {label}: {rcpt}")
    code_resp = _retry(
        lambda: requests.post(
            ENDPOINT, json={"jsonrpc": "2.0", "id": 1, "method": "gen_getContractCode", "params": [addr]}, timeout=20
        ).json()
    )
    onchain = base64.b64decode(code_resp["result"])
    if onchain != raw:
        raise RuntimeError(f"Parity mismatch for {path}")
    parity = {
        "file": str(path).replace("\\", "/"),
        "address": addr,
        "bytes": len(onchain),
        "onchain_sha256": hashlib.sha256(onchain).hexdigest(),
        "exact_match": True,
    }
    records.append({"label": label, "tx_hash": tx_hex, "explorer_url": f"{EXPLORER_BASE}/transactions/{tx_hex}", "contract_address": addr, "votes": cd.get("votes") or {}})
    _log(f"  DEPLOYED {label} -> {addr} | parity={len(onchain)}B exact | tx={tx_hex}")
    return addr, parity


def main() -> None:
    sha = _git_sha()
    acct = create_account()
    cl = create_client(chain=studionet, endpoint=ENDPOINT, account=acct)
    _retry(lambda: cl.fund_account(address=acct.address, amount=10**21))
    time.sleep(2)

    records: list[dict] = []
    # Deploy VerityCitationJudge() then VerityAuditVault(judge_addr) then Judge.set_vault(vault_addr)
    judge_addr, judge_parity = _deploy(cl, pathlib.Path("contracts/verity_citation_judge.py"), [], "deploy_verity_judge_v2", records)
    vault_addr, vault_parity = _deploy(cl, pathlib.Path("contracts/verity_audit_vault.py"), [judge_addr], "deploy_verity_vault_v2", records)

    _log("Wiring VerityCitationJudge.bind_vault(vault_addr)...")
    tx = _retry(lambda: cl.write_contract(address=judge_addr, function_name="bind_vault", args=[vault_addr], value=0, leader_only=False, fees=_fees(cl)))
    tx_hex = _hex(tx)
    rcpt = _wait(cl, tx)
    cd = rcpt.get("consensus_data") or {}
    records.append({"label": "wire_judge_bind_vault", "tx_hash": tx_hex, "explorer_url": f"{EXPLORER_BASE}/transactions/{tx_hex}", "votes": cd.get("votes") or {}})
    _log(f"  WIRED bind_vault -> {vault_addr} | tx={tx_hex}")

    proof_path = pathlib.Path("deploy/proof.json")
    proof = json.loads(proof_path.read_text(encoding="utf-8")) if proof_path.exists() else {}
    proof["v2_inconclusive_exhaustion_fix"] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "deployed_commit_sha": sha,
        "judge_address": judge_addr,
        "vault_address": vault_addr,
        "code_parity": {"judge": judge_parity, "vault": vault_parity},
        "transactions": records,
    }
    proof_path.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
    _log(f"\nVERITY V2 DEPLOYED & PARITY-VERIFIED. Updated {proof_path}")


if __name__ == "__main__":
    main()
