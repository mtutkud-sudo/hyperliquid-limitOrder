import os
import asyncio
import discord
import traceback
import math
from decimal import Decimal
from dotenv import load_dotenv
from eth_account import Account

# Hyperliquid SDK
from hyperliquid.info import Info
from hyperliquid.exchange import Exchange
from hyperliquid.utils import constants
from hyperliquid.utils.signing import get_timestamp_ms

# 設定読み込み
load_dotenv()

PRIVATE_KEY = os.getenv("HYPERLIQUID_PRIVATE_KEY")
VAULT_ADDRESS = os.getenv("VAULT_ADDRESS")
DISCORD_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID"))
SYMBOL_PAIR = os.getenv("SYMBOL", "XAUT/USDC")
DISCOUNT_PCT = float(os.getenv("DISCOUNT_PERCENT", 2.0)) / 100
ORDER_SIZE = float(os.getenv("ORDER_SIZE", 0.01))
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", 10))
PRICE_TOLERANCE = float(os.getenv("PRICE_TOLERANCE", 0.1)) / 100

if not VAULT_ADDRESS:
    print("❌ エラー: .envに VAULT_ADDRESS が設定されていません。")
    exit(1)

# Discord Setup
intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

class TradingBot:
    def __init__(self):
        self.is_running = True 
        
        self.wallet = Account.from_key(PRIVATE_KEY)
        self.agent_address = self.wallet.address
        self.vault_address = VAULT_ADDRESS
        
        print(f"🔑 Agent Address: {self.agent_address}")
        print(f"🏦 Vault Address: {self.vault_address}")

        self.info = Info(constants.MAINNET_API_URL, skip_ws=True)
        self.exchange = Exchange(
            self.wallet, 
            constants.MAINNET_API_URL,
            account_address=self.vault_address
        )
        
        self.coin_name = None
        self.asset_id = None
        self.sz_decimals = 0
        self.price_decimals = 2 # デフォルト値（自動更新されます）
        self.current_oid = None
        self.current_price = None
        self.start_time = get_timestamp_ms()
        self.processed_fills = set()

    async def initialize(self):
        print("🔄 メタデータを取得中...")
        spot_meta = await asyncio.to_thread(self.info.spot_meta)
        target_base = SYMBOL_PAIR.split("/")[0]
        
        found = False
        for token in spot_meta["tokens"]:
            if token["name"] == target_base:
                for universe_item in spot_meta["universe"]:
                    if universe_item["tokens"][0] == token["index"]:
                        self.coin_name = universe_item["name"]
                        self.asset_id = universe_item["index"] + 10000
                        self.sz_decimals = token["szDecimals"]
                        print(f"✅ Symbol Found: {self.coin_name} (Base: {target_base})")
                        found = True
                        break
            if found: break
        
        if not found:
            raise Exception(f"Symbol {SYMBOL_PAIR} not found.")

        # 初回の価格桁数判定
        await self.update_precision_from_book()

    async def update_precision_from_book(self):
        """板情報を見て、現在の価格の桁数（Tick Size）を自動判定する"""
        try:
            l2_snapshot = await asyncio.to_thread(self.info.l2_snapshot, self.coin_name)
            levels = l2_snapshot["levels"]
            
            # 買い板(levels[0])の一番上の価格を見て桁数を判定
            if levels[0]:
                best_bid_str = levels[0][0]["px"] # 文字列として取得 (例: "5045.10")
                if "." in best_bid_str:
                    decimals = len(best_bid_str.split(".")[1])
                    self.price_decimals = decimals
                    print(f"📏 板情報から価格精度を自動設定: {self.price_decimals} 桁 (例: {best_bid_str})")
                else:
                    self.price_decimals = 0
        except Exception as e:
            print(f"⚠️ 桁数判定エラー: {e}")

    async def get_mid_price(self):
        try:
            l2_snapshot = await asyncio.to_thread(self.info.l2_snapshot, self.coin_name)
            levels = l2_snapshot["levels"]
            if not levels[0] or not levels[1]:
                return None
            
            bid = float(levels[0][0]["px"])
            ask = float(levels[1][0]["px"])
            
            # ついでに桁数も再チェック（動的対応）
            bid_str = levels[0][0]["px"]
            if "." in bid_str:
                self.price_decimals = len(bid_str.split(".")[1])

            return (bid + ask) / 2
        except Exception as e:
            print(f"⚠️ Price fetch error: {e}")
            return None

    async def cancel_order(self):
        if self.current_oid:
            print(f"🗑️ Canceling order {self.current_oid}...")
            try:
                result = await asyncio.to_thread(
                    self.exchange.cancel, 
                    self.coin_name, 
                    self.current_oid
                )
                if result["status"] == "ok":
                    print("✅ Cancel successful")
                else:
                    print(f"❌ Cancel failed: {result}")
            except Exception as e:
                print(f"❌ Cancel Exception: {e}")
            
            self.current_oid = None
            self.current_price = None

    def round_price(self, price):
        """自動判定された桁数に合わせて価格を丸める"""
        fmt = f"{{:.{self.price_decimals}f}}"
        return fmt.format(price)

    async def place_order(self, price):
        # 自動判定された桁数で丸める
        px_str = self.round_price(price)
        sz_str = f"{ORDER_SIZE:.{self.sz_decimals}f}" # サイズもメタデータの桁数に合わせる
        
        print(f"🚀 Placing Order: {sz_str} @ {px_str}")
        
        try:
            order_result = await asyncio.to_thread(
                self.exchange.order,
                self.coin_name,
                True, # is_buy
                float(sz_str),
                float(px_str),
                {"limit": {"tif": "Gtc"}}
            )
            
            if order_result["status"] == "ok":
                status = order_result["response"]["data"]["statuses"][0]
                if "resting" in status:
                    self.current_oid = status["resting"]["oid"]
                    self.current_price = float(px_str) # 丸めた価格を保存
                    print(f"✅ Order Placed: OID {self.current_oid}")
                    return True
                elif "filled" in status:
                    print("⚡ Order immediately filled!")
                    await self.notify_discord(f"⚡ 注文が即時約定しました！ @ {px_str}")
                    return True
                else:
                    print(f"⚠️ Order status unknown: {status}")
            else:
                print(f"❌ Order API returned error: {order_result}")
                await self.notify_discord(f"❌ API Error: {order_result['response']}")
                
        except Exception as e:
            print(f"🚨 Order Exception: {e}")
            traceback.print_exc()
            return False

    async def check_fills(self):
        try:
            fills = await asyncio.to_thread(self.info.user_fills, self.vault_address)
            
            for fill in fills:
                if fill["coin"] != self.coin_name: continue
                if fill["time"] < self.start_time: continue

                fill_id = f"{fill['tid']}_{fill['time']}"
                if fill_id in self.processed_fills: continue
                
                self.processed_fills.add(fill_id)
                msg = f"💰 **約定通知** {fill['side']} {fill['sz']} @ {fill['px']}"
                print(f"✅ Fill: {msg}")
                await self.notify_discord(msg)
                self.current_oid = None 

        except Exception as e:
            print(f"⚠️ Check fills error: {e}")

    async def notify_discord(self, message):
        try:
            channel = client.get_channel(CHANNEL_ID)
            if channel:
                await channel.send(message)
        except:
            pass

    async def run_loop(self):
        print("🤖 Trading loop started...")
        while True:
            try:
                if not self.is_running:
                    await asyncio.sleep(1)
                    continue

                mid_price = await self.get_mid_price()
                if not mid_price:
                    await asyncio.sleep(CHECK_INTERVAL)
                    continue

                target_price = mid_price * (1 - DISCOUNT_PCT)
                
                if self.current_oid is None:
                    await self.place_order(target_price)
                
                else:
                    if self.current_price:
                        # 価格変動チェック（丸め誤差を考慮して比較）
                        current = self.current_price
                        target = float(self.round_price(target_price))
                        
                        diff = abs(target - current) / current
                        
                        # 0.5%以上の変動かつ、価格がTickサイズ以上動いている場合のみ更新
                        if diff > PRICE_TOLERANCE and target != current:
                            print(f"📉 Price moved {diff*100:.2f}%. Replacing...")
                            await self.cancel_order()
                            await asyncio.sleep(1)
                            await self.place_order(target_price)
                        else:
                            pass

                await self.check_fills()

            except Exception as e:
                print(f"🚨 Loop Error: {e}")
                traceback.print_exc()
            
            await asyncio.sleep(CHECK_INTERVAL)

bot = TradingBot()

@client.event
async def on_ready():
    print(f'🤖 Discord Bot Logged in as {client.user}')
    try:
        await bot.initialize()
        client.loop.create_task(bot.run_loop())
    except Exception as e:
        print(f"❌ Init failed: {e}")

@client.event
async def on_message(message):
    if message.author == client.user: return
    if message.channel.id != CHANNEL_ID: return

    if message.content == '!start':
        bot.is_running = True
        await message.channel.send("🚀 開始")
    elif message.content == '!stop':
        bot.is_running = False
        await message.channel.send("⏸️ 停止")
        await bot.cancel_order()
    elif message.content == '!status':
        status = "稼働中" if bot.is_running else "停止中"
        await message.channel.send(f"📊 {status} (Order: {bot.current_price})")

if __name__ == "__main__":
    client.run(DISCORD_TOKEN)
