"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

"""
Handlers required by the wallet operations
"""

import datetime
import json
import os
import time

import jwt
from bitcoin.wallet import P2PKHBitcoinAddress

from yadacoin.core.config import Config
from yadacoin.core.identity import Identity
from yadacoin.core.keyeventlog import KeyEventLog, public_key_address
from yadacoin.core.transactionutils import TU
from yadacoin.decorators.jwtauth import jwtauthwallet
from yadacoin.http.base import BaseHandler


def _wallet_templates():
    return os.path.join(os.path.dirname(__file__), "templates")


class WalletHandler(BaseHandler):
    def get_template_path(self):
        return _wallet_templates()

    async def get(self, path):
        """
        :return:
        """
        self.render("wallet.html")


class UnwrapHandler(BaseHandler):
    def get_template_path(self):
        return _wallet_templates()

    async def get(self, path):
        self.render("unwrap.html")


class GetAddressesHandler(BaseHandler):
    async def get(self):
        addresses = []
        async for x in self.config.mongo.async_db.child_keys.find():
            addresses.append(x["address"])
        addresses.append(self.config.address)

        return self.render_as_json({"addresses": list(set(addresses))})


class GetBalanceSum(BaseHandler):
    async def post(self):
        args = json.loads(self.request.body.decode())
        addresses = args.get("addresses", None)
        if not addresses:
            self.render_as_json({})
            return
        balance = 0.0
        for address in addresses:
            balance += await self.config.BU.get_wallet_balance(address)
        return self.render_as_json("{0:.8f}".format(balance))


@jwtauthwallet
class SendTransactionView(BaseHandler):
    async def prepare(self):
        # Mirror UnlockedHandler: credentialed CORS so operator cookie sessions
        # work from the web wallet (same as GET /unlocked).
        origin = (
            self.get_query_argument("origin", None)
            or self.request.headers.get("Origin")
            or "*"
        )
        if origin and origin[-1] == "/":
            origin = origin[:-1]
        self.set_header("Access-Control-Allow-Origin", origin)
        if origin != "*":
            self.set_header("Access-Control-Allow-Credentials", "true")
        self.set_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.set_header("Access-Control-Expose-Headers", "Content-Type")
        self.set_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type, Depth, User-Agent, X-File-Size, "
            "X-Requested-With, X-Requested-By, If-Modified-Since, X-File-Name, "
            "Cache-Control",
        )
        self.set_header("Access-Control-Max-Age", 600)
        await super(SendTransactionView, self).prepare()

    async def options(self):
        self.set_status(204)
        self.finish()

    async def post(self):
        if not await self.wallet_is_unlocked():
            return self.render_as_json({"error": "not authorized"})
        config = self.config
        args = json.loads(self.request.body.decode())
        to = args.get("address")
        outputs = args.get("outputs")
        value = float(args.get("value", 0))
        from_address = args.get("from")
        inputs = args.get("inputs")
        dry_run = args.get("dry_run")
        exact_match = args.get("exact_match", False)
        if args.get("batch"):
            result = await TU.send_batched(
                config,
                to,
                value,
                from_address=from_address,
                fee_per_tx=float(args.get("fee_per_tx", 0) or 0),
                dry_run=dry_run,
            )
            return self.render_as_json(result)
        txn = await TU.send(
            config,
            to,
            value,
            from_address=from_address,
            inputs=inputs,
            dry_run=dry_run,
            exact_match=exact_match,
            outputs=outputs,
        )
        return self.render_as_json(txn)


@jwtauthwallet
class UnlockedHandler(BaseHandler):
    async def prepare(self):
        origin = self.get_query_argument("origin", "*")
        if origin[-1] == "/":
            origin = origin[:-1]
        self.set_header("Access-Control-Allow-Origin", origin)
        self.set_header("Access-Control-Allow-Credentials", "true")
        self.set_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.set_header("Access-Control-Expose-Headers", "Content-Type")
        self.set_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type, Depth, User-Agent, X-File-Size, X-Requested-With, X-Requested-By, If-Modified-Since, X-File-Name, Cache-Control",
        )
        self.set_header("Access-Control-Max-Age", 600)
        await super(UnlockedHandler, self).prepare()

    async def get(self):
        if await self.wallet_is_unlocked():
            return self.render_as_json({"unlocked": True})

        return self.render_as_json({"unlocked": False})


class UnlockHandler(BaseHandler):
    def get_template_path(self):
        return _wallet_templates()

    async def get(self):
        """
        :return:
        """
        self.render("auth.html")

    async def post(self):
        try:
            key_or_wif = self.get_body_argument("key_or_wif")
            expires = self.get_body_argument("expires", 23040)
        except:
            try:
                json_body = json.loads(self.request.body.decode())
            except (json.JSONDecodeError, UnicodeDecodeError):
                self.set_status(400)
                return self.render_as_json(
                    {"status": "error", "message": "invalid request body"}
                )
            key_or_wif = json_body.get("key_or_wif")
            expires = json_body.get("expires", 23040)
        # Reject empty/missing credentials. Several config secrets (e.g. seed,
        # xprv) default to "" when not configured; without this guard an empty
        # submission would match an unset secret and unlock the wallet.
        valid_secrets = [
            secret
            for secret in (
                self.config.wif,
                self.config.private_key,
                self.config.seed,
            )
            if secret
        ]
        if key_or_wif and key_or_wif in valid_secrets:
            # If a KEL identity is active for this node's username, direct the
            # user to the second-factor unlock flow instead of WIF auth.
            from yadacoin.core.identityannouncement import IdentityAnnouncement

            node_username = getattr(self.config, "username", "") or ""
            if node_username.strip():
                identity = await IdentityAnnouncement.get_by_username(node_username)
                if identity:
                    self.set_status(403)
                    return self.render_as_json(
                        {
                            "status": "error",
                            "message": "a KEL identity is active — use the KEL second factor to authenticate.",
                        }
                    )
            # Stamp the session's issue time into both the cookie and the JWT so
            # they share one revocation cutoff: re-unlocking advances the stored
            # timestamp and invalidates every previously issued session.
            issued_at = time.time()
            self.set_secure_cookie("key_or_wif", str(issued_at))

            # Clamp the caller-supplied session lifetime to a sane bound so a
            # token cannot be minted with an effectively unlimited expiry.
            max_expires = 86400  # 24 hours
            try:
                expires_seconds = int(expires)
            except (TypeError, ValueError):
                expires_seconds = 23040
            expires_seconds = max(1, min(expires_seconds, max_expires))

            payload = {
                "timestamp": issued_at,
                "key_or_wif": "true",
                "exp": datetime.datetime.utcnow()
                + datetime.timedelta(seconds=expires_seconds),
            }

            self.encoded = jwt.encode(
                payload, self.config.jwt_secret_key, algorithm="ES256"
            )
            await self.config.mongo.async_db.config.update_one(
                {"key": "jwt"}, {"$set": {"key": "jwt", "value": payload}}, upsert=True
            )
            return self.render_as_json({"token": self.encoded})
        else:
            self.set_status(400)
            self.write(
                {
                    "status": "error",
                    "message": "Wrong private key or WIF. You must provide the private key or WIF of the currently running server.",
                }
            )
            self.set_header("Content-Type", "application/json")
            return self.finish()


class SentPendingTransactionsView(BaseHandler):
    async def get(self):
        public_key = self.get_query_argument("public_key")
        include_zero = self.get_query_argument("include_zero", False)
        page = int(self.get_query_argument("page", 1)) - 1

        query = {
            "public_key": public_key,
        }
        if not include_zero:
            query["outputs.value"] = {"$gt": 0}
        pending_txns = (
            await self.config.mongo.async_db.miner_transactions.find(
                query,
                {"_id": 0},
            )
            .sort([("time", -1)])
            .skip(page * 10)
            .limit(10)
            .to_list(10)
        )

        return self.render_as_json({"past_pending_transactions": pending_txns})


class SentTransactionsView(BaseHandler):
    async def get(self):
        public_key = self.get_query_argument("public_key")
        include_zero = self.get_query_argument("include_zero", False)
        page = int(self.get_query_argument("page", 1)) - 1
        query = [
            {
                "$match": {
                    "transactions.inputs.0": {"$exists": True},
                    "transactions.public_key": public_key,
                }
            },
            {"$unwind": "$transactions"},
            {
                "$match": {
                    "transactions.inputs.0": {"$exists": True},
                    "transactions.public_key": public_key,
                }
            },
            {"$sort": {"transactions.time": -1}},
            {"$skip": page * 10},
            {"$limit": 10},
        ]
        if not include_zero:
            query[0]["$match"]["transactions.outputs.value"] = {"$gt": 0}
            query[2]["$match"]["transactions.outputs.value"] = {"$gt": 0}
        txns = self.config.mongo.async_db.blocks.aggregate(query)

        return self.render_as_json(
            {
                "past_transactions": [x["transactions"] async for x in txns],
            }
        )


class ReceivedPendingTransactionsView(BaseHandler):
    async def get(self):
        public_key = self.get_query_argument("public_key")
        include_zero = self.get_query_argument("include_zero", False)
        page = int(self.get_query_argument("page", 1)) - 1
        address = public_key_address(public_key)
        query = {
            "outputs.to": address,
            "public_key": {"$ne": public_key},
        }
        if not include_zero:
            query["outputs.value"] = {"$gt": 0}
        pending_txns = (
            await self.config.mongo.async_db.miner_transactions.find(
                query,
                {"_id": 0},
            )
            .sort([("time", -1)])
            .skip(page * 10)
            .limit(10)
            .to_list(10)
        )

        return self.render_as_json({"past_pending_transactions": pending_txns})


class ReceivedTransactionsView(BaseHandler):
    async def get(self):
        public_key = self.get_query_argument("public_key")
        include_zero = self.get_query_argument("include_zero", False)
        page = int(self.get_query_argument("page", 1)) - 1
        address = public_key_address(public_key)
        query = [
            {
                "$match": {
                    "transactions.outputs.to": address,
                    "transactions.outputs.value": {"$gt": 0},
                    "$or": [
                        {
                            "transactions": {
                                "$elemMatch": {"public_key": {"$ne": public_key}}
                            }
                        },
                        {
                            "public_key": public_key,
                            "transactions.inputs.0": {"$exists": False},
                        },
                    ],
                }
            },
            {"$unwind": "$transactions"},
            {
                "$match": {
                    "transactions.outputs.to": address,
                    "transactions.outputs.value": {"$gt": 0},
                    "$or": [
                        {"transactions.public_key": {"$ne": public_key}},
                        {
                            "public_key": public_key,
                            "transactions.inputs.0": {"$exists": False},
                        },
                    ],
                }
            },
            {"$sort": {"transactions.time": -1}},
            {"$skip": page * 10},
            {"$limit": 10},
        ]
        if not include_zero:
            query[0]["$match"]["transactions.outputs.value"] = {"$gt": 0}
            query[2]["$match"]["transactions.outputs.value"] = {"$gt": 0}
        txns = self.config.mongo.async_db.blocks.aggregate(query)

        return self.render_as_json(
            {
                "past_transactions": [x["transactions"] async for x in txns],
            }
        )


class TransactionConfirmationsHandler(BaseHandler):
    async def get(self):
        txn_id = self.get_query_argument("id").replace(" ", "+")
        result = await self.config.mongo.async_db.blocks.find_one(
            {"transactions.id": txn_id}, {"_id": 0}, sort=[("transactions.time", -1)]
        )
        return self.render_as_json(
            {
                "confirmations": (
                    self.config.LatestBlock.block.index - result["index"]
                    if result
                    else 0
                )
            }
        )

    async def post(self):
        data = json.loads(self.request.body)
        results = []
        for txn_id in data["txn_ids"]:
            result = await self.config.mongo.async_db.blocks.find_one(
                {"transactions.id": txn_id},
                {"_id": 0},
                sort=[("transactions.time", -1)],
            )
            results.append(
                {
                    "txn_id": txn_id,
                    "confirmations": (
                        self.config.LatestBlock.block.index - result["index"]
                        if result
                        else 0
                    ),
                }
            )
        return self.render_as_json({"confirmations": results})


class PaymentHandler(BaseHandler):
    async def get(self):
        newer_than = self.get_query_argument("newer_than", None)
        to_address = self.get_query_argument("to_address", None)
        from_address = self.get_query_argument("from_address", None)
        try:
            identity = Identity.from_dict(
                json.loads(self.get_secure_cookie("identity"))
            )
        except:
            return self.redirect("/logout")
        query = [
            {
                "$match": {
                    "$and": [
                        {"transactions.outputs.to": to_address},
                        {"transactions.outputs.to": from_address or to_address},
                    ]
                }
            },
            {"$unwind": "$transactions"},
            {
                "$match": {
                    "$and": [
                        {"transactions.outputs.to": to_address},
                        {"transactions.outputs.to": from_address or to_address},
                    ]
                }
            },
            {"$project": {"_id": 0, "txn": "$transactions"}},
        ]
        if newer_than:
            query.append({"$match": {"txn.time": {"$gt": int(newer_than)}}})
        query.append({"$sort": {"txn.time": -1}})
        result = self.config.mongo.async_db.blocks.aggregate(query)
        pending_query = [
            {
                "$match": {
                    "$and": [
                        {"outputs.to": to_address},
                        {"outputs.to": from_address or to_address},
                    ]
                }
            },
            {
                "$project": {
                    "_id": 0,
                    "pending": True,
                    "outputs": "$outputs",
                    "inputs": "$inputs",
                    "id": "$id",
                    "hash": "$hash",
                    "time": "$time",
                    "public_key": "$public_key",
                }
            },
        ]
        if newer_than:
            pending_query.append({"$match": {"time": {"$gt": int(newer_than)}}})
        pending_query.append({"$sort": {"time": -1}})
        pending = self.config.mongo.async_db.miner_transactions.aggregate(pending_query)
        mempool = [
            x
            async for x in pending
            if to_address != public_key_address(x["public_key"])
        ]
        blockchain = [
            x["txn"]
            async for x in result
            if to_address != public_key_address(x["txn"]["public_key"])
        ]
        return self.render_as_json({"payments": blockchain + mempool})


class ValidateAddressHandler(BaseHandler):
    async def get(self):
        address = self.get_argument("address")
        return self.render_as_json(
            {"status": Config().address_is_valid(address), "address": address}
        )


class TransactionByIdHandler(BaseHandler):
    async def get(self):
        txn_id = self.get_query_argument("id").replace(" ", "+")
        best_mt_txn = await self.config.mongo.async_db.miner_transactions.find_one(
            {"id": txn_id}, {"_id": 0}, sort=[("time", -1)]
        )
        if best_mt_txn:
            best_mt_txn["mempool"] = True
        result = await self.config.mongo.async_db.blocks.find_one(
            {"transactions.id": txn_id}, {"_id": 0}, sort=[("transactions.time", -1)]
        )
        all_block_txn = []
        if result:
            for txn in result["transactions"]:
                if txn["id"] == txn_id:
                    all_block_txn.append(txn)

        best_block_txn = None
        if all_block_txn:
            best_block_txn = sorted(
                all_block_txn, key=lambda x: int(x["time"]), reverse=True
            )[0]

        if best_mt_txn and best_block_txn:
            return self.render_as_json(
                best_mt_txn
                if int(best_mt_txn["time"]) >= int(best_block_txn["time"])
                else best_block_txn
            )
        elif best_mt_txn or best_block_txn:
            return self.render_as_json(best_mt_txn if best_mt_txn else best_block_txn)
        else:
            self.status_code = 404
            return self.render_as_json({"status": False, "message": "user not found"})


class ConvertPublicKeyToAddressHandler(BaseHandler):
    async def get(self):
        public_key = self.get_query_argument("public_key")
        return self.render_as_json(
            {
                "address": public_key_address(public_key),
                "public_key": public_key,
            }
        )


class FeeEstimateHandler(BaseHandler):
    async def get(self):
        # Fetch up to 1000 transactions with non-zero fees
        cursor = self.config.mongo.async_db.miner_transactions.aggregate(
            [
                {"$match": {"transactions.fee": {"$gt": 0}}},
                {"$project": {"fee": "$transactions.fee"}},
                {"$sort": {"fee": -1}},
                {"$limit": 1000},
            ]
        )

        txns = await cursor.to_list(length=1000)

        if len(txns) < 1000:
            self.write(
                {
                    "status": "not_congested",
                    "txns_count": len(txns),
                    "message": "Block not full. Any non-zero fee likely to be accepted.",
                    "recommended_fee": 0.00,  # or any minimum you consider valid
                }
            )
            return

        fees = [round(tx["fee"], 8) for tx in txns]
        estimate = {
            "min_fee": fees[-1],
            "median_fee": fees[len(fees) // 2],
            "percentile_25_fee": fees[len(fees) // 4],
            "percentile_75_fee": fees[3 * len(fees) // 4],
            "max_fee": fees[0],
        }

        self.write(
            {
                "status": "congested",
                "txns_considered": len(fees),
                "fee_estimate": estimate,
            }
        )


class UnwrapFulfillmentHandler(BaseHandler):
    async def get(self):
        address = self.get_query_argument("address", "").strip()
        if not address:
            self.set_status(400)
            return self.write({"error": "address required"})
        relationships = set()
        cursor = self.config.mongo.async_db.blocks.aggregate(
            [
                {"$match": {"transactions.outputs.to": address}},
                {"$unwind": "$transactions"},
                {
                    "$match": {
                        "transactions.outputs": {
                            "$elemMatch": {"to": address, "value": {"$gt": 0}}
                        },
                        "transactions.relationship": {"$type": "string", "$ne": ""},
                    }
                },
                {"$project": {"relationship": "$transactions.relationship", "_id": 0}},
            ]
        )
        async for doc in cursor:
            relationships.add(doc.get("relationship"))
        pending = self.config.mongo.async_db.miner_transactions.find(
            {
                "outputs": {"$elemMatch": {"to": address, "value": {"$gt": 0}}},
                "relationship": {"$type": "string", "$ne": ""},
            },
            {"_id": 0, "relationship": 1},
        )
        async for doc in pending:
            relationships.add(doc.get("relationship"))
        self.write({"relationships": [rel for rel in relationships if rel]})



class KelWalletHistoryHandler(BaseHandler):
    """Transaction history aggregated across all addresses in a KEL.

    Query:
      address  (required) — any current or historical KEL/PQ address
      limit    (optional, default 50, max 200)
      page     (optional, 1-based)
      include_rotations (optional) — include zero-value KEL rotation events
    """

    KEL_HASH_FIELDS = (
        "public_key_hash",
        "prerotated_key_hash",
        "twice_prerotated_key_hash",
        "confirming_public_key_hash",
        "confirming_prerotated_key_hash",
        "confirming_twice_prerotated_key_hash",
    )

    async def get(self):
        address = (self.get_query_argument("address", "") or "").strip()
        if not address:
            self.set_status(400)
            return self.write({"status": False, "message": "address required"})
        try:
            limit = int(self.get_query_argument("limit", "50"))
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, 200))
        try:
            page = int(self.get_query_argument("page", "1"))
        except (TypeError, ValueError):
            page = 1
        page = max(1, page)
        include_rotations = str(
            self.get_query_argument("include_rotations", "0")
        ).lower() in ("1", "true", "yes")

        try:
            addresses = set(
                await KeyEventLog.get_kel_addresses(
                    address=address, onchain_only=True
                )
                or []
            )
        except Exception:
            addresses = set()
        addresses.add(address)

        log = []
        try:
            log = await KeyEventLog.get_log(address=address, onchain_only=False) or []
        except Exception:
            log = []

        public_keys = set()
        log_ids = set()
        for txn in log:
            for attr in ("public_key", "confirming_public_key"):
                value = getattr(txn, attr, "") or ""
                if isinstance(value, str) and value:
                    public_keys.add(value)
            for rotation in getattr(txn, "rotations", None) or []:
                value = getattr(rotation, "public_key", "") or ""
                if isinstance(value, str) and value:
                    public_keys.add(value)
            tid = getattr(txn, "transaction_signature", "") or ""
            if tid:
                log_ids.add(tid)

        db = self.config.mongo.async_db
        docs = {}

        def _add_doc(txn, confirmed, block_index=None):
            tid = txn.get("id")
            if not tid:
                return
            existing = docs.get(tid)
            if existing and existing.get("_confirmed") and not confirmed:
                return
            docs[tid] = {
                "txn": txn,
                "_confirmed": bool(confirmed),
                "_block_index": block_index,
            }

        def _match_clauses(prefix, addrs, pubkeys):
            p = f"{prefix}." if prefix else ""
            clauses = []
            if addrs:
                addrs_list = list(addrs)
                clauses.append({f"{p}outputs.to": {"$in": addrs_list}})
                for field in self.KEL_HASH_FIELDS:
                    clauses.append({f"{p}{field}": {"$in": addrs_list}})
            if pubkeys:
                pub_list = list(pubkeys)
                clauses.append({f"{p}public_key": {"$in": pub_list}})
                clauses.append({f"{p}confirming_public_key": {"$in": pub_list}})
            return clauses

        initial_clauses = _match_clauses("", addresses, public_keys)
        if initial_clauses:
            txn_or = {"$or": initial_clauses}
            block_txn_or = {"$or": _match_clauses("transactions", addresses, public_keys)}
            pipeline = [
                {"$match": {"transactions": {"$elemMatch": txn_or}}},
                {"$unwind": "$transactions"},
                {"$match": block_txn_or},
                {"$project": {"_id": 0, "index": 1, "txn": "$transactions"}},
            ]
            async for row in db.blocks.aggregate(pipeline, allowDiskUse=True):
                _add_doc(row.get("txn") or {}, True, row.get("index"))
            async for txn in db.miner_transactions.find(txn_or):
                _add_doc(txn, False)

        source_ids = {
            tid
            for tid, wrapped in docs.items()
            if any(
                isinstance(out, dict) and out.get("to") in addresses
                for out in (wrapped.get("txn", {}).get("outputs") or [])
            )
        }
        source_ids.update(log_ids)
        input_ids_to_find = list(source_ids)
        for start in range(0, len(input_ids_to_find), 400):
            chunk = input_ids_to_find[start : start + 400]
            if not chunk:
                continue
            spend_clauses = [{"transactions.inputs.id": {"$in": chunk}}]
            block_pipeline = [
                {
                    "$match": {
                        "transactions": {
                            "$elemMatch": {"inputs.id": {"$in": chunk}}
                        }
                    }
                },
                {"$unwind": "$transactions"},
                {"$match": spend_clauses[0]},
                {"$project": {"_id": 0, "index": 1, "txn": "$transactions"}},
            ]
            async for row in db.blocks.aggregate(
                block_pipeline, allowDiskUse=True
            ):
                _add_doc(row.get("txn") or {}, True, row.get("index"))
            async for txn in db.miner_transactions.find(
                {"inputs.id": {"$in": chunk}}
            ):
                _add_doc(txn, False)

        items = []
        for tid, wrapped in docs.items():
            txn = wrapped.get("txn") or {}
            outputs = txn.get("outputs") or []
            inputs = txn.get("inputs") or []
            input_ids = {
                inp.get("id")
                for inp in inputs
                if isinstance(inp, dict) and inp.get("id")
            }
            signed_by_us = (
                txn.get("public_key") in public_keys
                or txn.get("confirming_public_key") in public_keys
            )
            spends_ours = bool(input_ids & source_ids)
            is_ours = signed_by_us or spends_ours

            owned_for_txn = set(addresses)
            kel_field_addresses = set()
            if is_ours:
                for field in self.KEL_HASH_FIELDS:
                    value = txn.get(field) or ""
                    if value:
                        owned_for_txn.add(value)
                        kel_field_addresses.add(value)
            received = sum(
                float(out.get("value") or 0.0)
                for out in outputs
                if isinstance(out, dict)
                and out.get("to") in addresses
                and out.get("to") not in kel_field_addresses
            )
            sent = (
                sum(
                    float(out.get("value") or 0.0)
                    for out in outputs
                    if isinstance(out, dict)
                    and out.get("to") not in owned_for_txn
                )
                if is_ours
                else 0.0
            )
            fee = float(txn.get("fee") or 0.0) + float(
                txn.get("masternode_fee") or 0.0
            )
            if is_ours and sent > 0:
                direction = "sent"
                amount = sent
            elif received > 0:
                direction = "received"
                amount = received
            else:
                direction = "rotation"
                amount = 0.0
            if direction == "received" and is_ours and received > 0:
                direction = "self"
            if direction in ("rotation", "self") and not include_rotations:
                continue

            txn_time = txn.get("time")
            if txn_time is None:
                txn_time = 0
            confirmed = bool(wrapped.get("_confirmed"))
            if is_ours and sent > 0:
                net_amount = -(sent + fee)
            elif direction == "received":
                net_amount = received
            else:
                net_amount = 0.0
            items.append(
                {
                    "id": tid,
                    "hash": txn.get("hash") or tid,
                    "time": int(txn_time),
                    "version": txn.get("version"),
                    "confirmed": confirmed,
                    "pending": not confirmed,
                    "block_index": wrapped.get("_block_index"),
                    "direction": direction,
                    "amount": f"{amount:.8f}",
                    "net_amount": f"{net_amount:.8f}",
                    "received_amount": f"{received:.8f}",
                    "sent_amount": f"{sent:.8f}",
                    "fee": f"{fee:.8f}",
                    "inputs": sorted(input_ids),
                    "outputs": [
                        {
                            "to": out.get("to"),
                            "value": float(out.get("value") or 0.0),
                        }
                        for out in outputs
                        if isinstance(out, dict)
                    ],
                    "public_key": txn.get("public_key") or "",
                    "public_key_hash": txn.get("public_key_hash") or "",
                    "confirming_public_key_hash": txn.get(
                        "confirming_public_key_hash"
                    )
                    or "",
                }
            )

        def _sort_key(item):
            return (
                1 if item["pending"] else 0,
                -(item["time"] or 0),
                item["id"] or "",
            )

        items.sort(key=_sort_key)
        total = len(items)
        start = (page - 1) * limit
        page_items = items[start : start + limit]
        return self.render_as_json(
            {
                "status": True,
                "address": address,
                "kel_addresses": sorted(addresses),
                "transactions": page_items,
                "total": total,
                "limit": limit,
                "page": page,
                "has_more": start + len(page_items) < total,
            }
        )


WALLET_HANDLERS = [
    (r"/unwrap-fulfillment", UnwrapFulfillmentHandler),
    (r"/wallet?([\/a-z]+)", WalletHandler),
    (r"/unwrap?([\/a-z]+)", UnwrapHandler),
    (r"/get-addresses", GetAddressesHandler),
    (r"/get-balance-sum", GetBalanceSum),
    (r"/send-transaction", SendTransactionView),
    (r"/unlocked", UnlockedHandler),
    (r"/unlock", UnlockHandler),
    (r"/get-past-pending-sent-txns", SentPendingTransactionsView),
    (r"/get-wallet-history", KelWalletHistoryHandler),
    (r"/get-kel-wallet-history", KelWalletHistoryHandler),
    (r"/get-past-sent-txns", SentTransactionsView),
    (r"/get-past-pending-received-txns", ReceivedPendingTransactionsView),
    (r"/get-past-received-txns", ReceivedTransactionsView),
    (r"/get-transaction-confirmations", TransactionConfirmationsHandler),
    (r"/payment", PaymentHandler),
    (r"/validate-address", ValidateAddressHandler),
    (r"/get-transaction-by-id", TransactionByIdHandler),
    (r"/convert-public-key-to-address", ConvertPublicKeyToAddressHandler),
    (r"/fee-estimate", FeeEstimateHandler),
]
