#!/usr/bin/env python3
"""Build the price files that PineForge's checks, benchmarks and tutorial read, on your own computer.

    python3 scripts/fetch_prices.py prices                       all files, into the folder "prices"
    python3 scripts/fetch_prices.py prices btcusdt_15m_7d.csv    only the files that you name
    python3 scripts/fetch_prices.py --list                       what there is

It loads the prices from the exchange's own public archive (Binance, data.binance.vision) straight to
your computer, checks them and builds the files, the same to the byte everywhere. No account, no key,
no question. Python 3.8 or newer, nothing else.

How it checks: every file of the archive is held against the sum that the exchange publishes beside
it, and against the sum written below, which it had when this was tested. If the exchange has another
file by now, the script names it and builds nothing: other prices would give other results. Each
finished file has its own sum below, too. You can stop it at any time; run it again, and it goes on
from there. It loads four files at a time and waits when the exchange asks for a pause.

On three days the exchange's one-minute files lack trades: 94 minutes stand there as if nobody had traded,
8 are cut short. Its files of single trades have them, so these 102 minutes are made out of those.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import errno
import hashlib
import http.client
import io
import os
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterator, NamedTuple

HOST = "data.binance.vision"
ARCHIVE = f"https://{HOST}/data/"
TERMS = "https://data.binance.vision/Binance_Vision-Terms_of_Use.pdf"
MINUTE = 60_000
MONTHS = ("January February March April May June July August September October November December").split()


class Source(NamedTuple):
    """One series in the exchange's archive. files: a month or a day, its size in bytes, its sum."""
    path: str
    minutes: int
    files: str


class Target(NamedTuple):
    """One finished file, made of the exchange's own bars of that size. first and last are its first and last bar, in UTC."""
    name: str
    source: str
    first: str
    last: str
    bars: int
    as_written: bool  # numbers as the archive writes them (75192.51000000) or without the zeros (75192.51)
    sha256: str
    what: str
    ends: str = "\n"  # of the lines; one file has always had the other kind


SOURCES = {
    "eth-1m": Source("futures/um/{span}/klines/ETHUSDT/1m/ETHUSDT-1m-{day}.zip", 1, """
2020-01 1606210 a3e4f209b53ba03eb5adbb9560faf88431cd268b1cc7890fce488fb7674f385e
2020-02 1612775 b5267b5dc4f45cb23aedede25b0586948d41fcbb8f79e3460351ebb182633ee4
2020-03 1735147 f4a6a230bf25a1d4f6a7f612d3a365e9bc8ea19a62e43b4eda6804cf923eca3f
2020-04 1664484 01023b5182512955021849e207592b10e28a750da7f705cbba34a44fa15936dd
2020-05 1715403 64708f859d8bfb51360835ed6cd97a23801b0a254c087639d5a2f6c7a5d51906
2020-06 1623214 6a61c20545009bb270c237d2d083f71274486069eb0f9f9e5fad377a40e20d4f
2020-07 1679725 dd83a3a8fa0f79ff086c7cb6d67af4c7e44f4e118f04f7a9af864200a63ee1f9
2020-08 1780244 3ecade833e5be335b5eb0a2c3bee4b1f09fe742c0b2c88a2185922c2fb28ad10
2020-09 1738905 20e851e03a8bf4414931db2974b21d1fe9c4f6f567172ea61296738e4a829a2a
2020-10 1741633 6d85dac37a0092cf8b9f687701afdd1d7b325e4471767eca5908cb3579842669
2020-11 1775136 0042b802f1dd09ef5b4cf1c53c54b11c76190ac147cff096da1df7a38c4c8444
2020-12 1844936 6a331abd5e2cbc53c3730ceb15545294a450209e0da4d4baa2cc241c872b59b1
2021-01 1971157 eec71d7526f3736012c0961fe9893d7f00947fe722709e45bbcd14d8b47b216f
2021-02 1768339 f0ad622d0add8de4d62974a79cbc4010216011bc7c2ae2c0ea5ce1a190564a38
2021-03 1926594 5f452486b3ba9fbc7ee98ede470501b7202d12744048f75088943590a0edc6ff
2021-04 1897960 b6ff07c1674a645b75578d7bf06c2fc616e0443b1c2fc5efb50f7fead2bee0f6
2021-05 2036282 3b8c11f3f8a87320b4a948b60257157b2920ef5363929a26f184bfe205f40446
2021-06 1931418 b06233d329610c0f38b65a8b10255393367172119fbbec9a135923329f396166
2021-07 1966947 13057ee33037fd9fb0cc063c6f28247e09fcf903023f7eac6ef59a6d6ada55d7
2021-08 1981272 c13383864ddebabe6f5e19e399a858fbc868b567e67e298b64703697a5419629
2021-09 1911350 33ea7e86283b55400613a6af94f0dcdf4c309bc7a8550011e931236f5bf1adc2
2021-10 1960163 244d0e66583023a557b8b5486a476a770d03dad315e2363ea426db62e404cf53
2021-11 1892524 b083257f558380a01d3eadd84c8d821ea4930c3eaa0a53d3317139e8d89b4b41
2021-12 1956211 c00acbd9a587da4ef3f8e1aea30b4e0746cbc33539280247fbcec301a030885a
2022-01 1943635 6b1f5eef19ba80942734c04dd77cf177c7d82bfcc165424a6b9ad005e30df787
2022-02 1770290 0a282034071d71093e41440a77eb6e5eecb9cb293191a05432df5de411a49782
2022-03 1922609 8dd4fbcefdc6ed44f580daadf7ee180a2206d2c56062efa4e9c29170509b7528
2022-04 1848537 f3d073fdcd87efc51b5eca9eda12bc1d6969832fedcc7279fac9189403c2ff3d
2022-05 1938461 ace5b3685a0e64d51b44e8c8028c04f74f4158728e1091c0ee6485e0af8c4a28
2022-06 1901973 fe28507344a66f351fff61708981dff001cccf5d07f6d1036431c9222a03df7b
2022-07 1969156 f74f6765b85cf5ecd3e566ad7c2bcd403a0cf13197a988a832b44f20d7208ca1
2022-08 1980362 04e0f53dc0acd9caf96e6cbd09ad4d65a1842e34f21ef878aeb9994d04853f95
2022-09 1905953 a063208820fa69a391071daf2ba30a2eebafc41f1de2b4dac34752980004d83c
2022-10 1906554 dfbf63b2f5e6131156cf6934cc414af4b08d4bd83bce6bb0c3ad8e843e084281
2022-11 1878009 28c780ededdc1f725869a5bc91edbaf570941b8d3e9fdd8ad815d32d74e07c16
2022-12 1862705 1e426fd43bd84ab244e8a47630d7b09084455dc68eee32eb5ccecd9950c68af6
2023-01 1886386 0f501c198dd70e9330e698d62fbaeaf8b4b94275a4157b859f9fc3de0498dfe4
2023-02 1722282 e19b3ba0cfb3121d51d0617a0b0f6889233d8d4e6ce6f391e573adfce2385c88
2023-03 1924989 277ce2cc1c7175df2d19ccebe081ff286bc3ef6eb028c698f86c4eca1b9b4989
2023-04 1840076 b900eb2661c1559133d58ea820a9c54d2a3fb0054ba148c7f0d86a1a790b267a
2023-05 1871691 5d75bb047ecbb013fabefd80e883b3dd6d21cd98bfbedb208147e5b2e7c395d6
2023-06 1811667 726c301fe41f23a79eed5a09ff556ffb9dbdfb54ce2a66fe2737ae61c33d07c1
2023-07 1829055 cd3bcf0ed40e17b4c4cbce1f6af1c8fe2be309db2fecdfc7436f7c453a15e177
2023-08 1789888 b0f54f67f3135d3f64ea2ca9a95f01fb18031c1b6d7ffbf552aa37e4965bcee5
2023-09 1742207 1d57af68d4f8d652bb6a4d78cd50b6ceecb4aff4b19a2cb59c7d1cba005dc386
2023-10 1848719 d14f90cbc8075341cf1dfe9cfc29dc1689a0b3c3adcc0c3a35ca360a5c78f651
2023-11 1839269 5eeb6b99e8dc6889fe9d317f373f4f587c4c8d35de9ee2854a6471d6fd7b3e1b
2023-12 1914277 6ebf84e9b991619d772af5d9835175c5e456688c33c72affa35b3aecbac30d09
2024-01 1918758 7fa68ec5fedc6eef175ed0af6e9f252062f6ceaca016106c265e6e4b724b5ef2
2024-02 1796355 de3f91fcd929d207b4382afd7a728c0f44527d6bdbcb0a585b01b0fe001e24ab
2024-03 1977193 dd10515a9b010920bac628f2ec600405ff8e41de7d0f81694fbf391ca54b86b2
2024-04 1896608 1856da8b501dbb831b9a5490e99be8564433c4a4d46de89200f0258c74dd4790
2024-05 1935350 d512aa43b5b6a5168fa1b6242fe4cf01c88e51c78bb9f4d202f0ca2e42338f96
2024-06 1842414 57e4b010904bbd754ee951ada7d9edd34bc4242379ae49fb66352e2c5f5cb525
2024-07 1934815 34a3729eb2f6dd1563715e085eb936a4034357d95cba2605b96cf1cb5c533b65
2024-08 1941203 2ccc1d0c491c63a6bfbabda39e8bd41e555a87052d77120199133e9e81bbf36c
2024-09 1852202 317e18ce04f6312b4a3de3b5504bef2001a92bf72cb8e4988e160ee327c9c737
2024-10 1907533 d1f340994285a075a97d7d0ed5e9aca3d82dadbba8f817b2f886188420a009f1
2024-11 1921220 4170f68dd576e8af35ecc9b19808dcb673c0423838bd560c7c4c1fabefdad5ad
2024-12 1981846 82018947075e35e5ac0a771bb97a22118008db2c6fb6a94f8c1a2c4ebb34d12b
2025-01 1962399 05e33ba3568c5381a36764097ea93917a7f1a93fadd1a0018e64bedb042526f6
2025-02 1786957 79c07ecaaa04a04d815f428d0617b84cc536afe95f5cb2fc62bd93c10c3adfa1
2025-03 1957769 82351bb41febb62d3680c761cf7cf9e29182435d9b4843e674ded63de3b29a32
2025-04 1895060 75ea6a45c8bed04294449ff7d56f047c235a36fac176736816c01d6892bd8687
2025-05 1986381 a2560653e2f602444d2201e44e77cdba6e48233649d22fb7e8c703ce9fc6277a
2025-06 1904828 189aa2e5daf3621f6f7f9fd58df763e0667592f3baf407270e0ad42399155c69
2025-07 1988465 e3af3ee3ac3251d313ad8987169d5c02bfd8c094bf047bbce9373eaf19ee479c
2025-08 2017496 8cd85f1c417c4c65cd32348f3e4e23c8b35dd4e5e59a20a187e2a74777bd6664
2025-09 1900520 dc1f5e05a0b873accd0ed2a854ee14086da03b08a581198b20b5658042c6dc5f
2025-10 1996726 c0b8d557384ce1cd77df8f08cb6775f350a531a1792fa9deceb05f51a3939438
2025-11 1931576 2dd6ded997100a92d11394eddccc54f1070b0fcf029c5e126859b5af80f6329e
2025-12 1941385 8fc3e01faeb240ed9f77e4ba8bbcdf42bb7b0c7004d35fe8010bd0fd9090e4a9
2026-01 1928094 0dc9c455c6d0735fe7e177d98a5088ab473c7fc1fa723710e783ff5dd49df4bb
2026-02 1790010 2109cab7fa27eee904a7d6d6dd982633579fc4091765dc8fa16c001f2da8a1c2
2026-03 1958005 d61eeba7aed3067525c6503bfbfd4f8d55585b846b67115eb85eeb1d2f857bf1
2026-04 1860146 fd01f08f331a0dcb5d89c718afb199f7cda63f43228b72ddda0bdd08bfd527c7
2026-05-01 61857 526075272b9c0d57e625444a45b683b3c6265ca82d2c13886ccc9205adc9c98a
2026-05-02 58606 d664c75608f46e7a2c6904e32be8a213eff65f1453da2089500b46722635e05a
2026-05-03 60464 fad3e25473bec7b59298163b894dcaa59bb0f1131d225a45757b30b81f6c8204
2026-05-04 64251 2cc4e849ddafee7028ddf8659167a4a7bcddc8e19f7c63fc7ff355fec50b1f67
"""),
    "eth-trades": Source("futures/um/{span}/trades/ETHUSDT/ETHUSDT-trades-{day}.zip", 0, """
2024-10-28 35415436 35eb2d6e76c6861a136e1644ccbb3e958359987c701d91de3f41ce15bb43ab51
2025-01-14 40038561 79963363314e531f55d7bb190b756cc4b970d88b882683cfb8962f9a606f01de
2025-01-29 44777454 b67646e05ff1409ec5d3199d3d752f292ec2327e214e4331d548e2e962f297e8
"""),
    "eth-15m": Source("futures/um/{span}/klines/ETHUSDT/15m/ETHUSDT-15m-{day}.zip", 15, """
2020-01 127343 be850bcde4421807ca925375f9f529a94e132be473382202f57ea49ff124c8d6
2020-02 124867 1ee452ca7e0874b3170e7e170c39516da1b4cbbc7760a715733fd47fcc79187c
2020-03 133674 5c16b4231cc0366d246b60c4daafc3c7fc7127aed43a7401b7b4743d1898f505
2020-04 128736 4fd06af73bdabdf6eb668dc738550a337cb8647a0c7c60b586abb39a9e3ba6ac
2020-05 132618 7095867a2ea3a9123469ec2bb13ea4865b7b092f6f2edf6c67c8a406852c1607
2020-06 126296 6e91d9437b28a7f6e47b43ccace4377456ca6cf75164affbbf1b5f33687f630b
2020-07 131141 323cdc8f50a1822c421d15f715d9d514d513c2c4ec479d4f656228b2e0f3944e
2020-08 136505 817d409f95802453bb62d34cb3a76475d863695429b3f62304a47dc858dacb98
2020-09 132883 44cb7ac27035e1abbfb0877d7a32e707c8bc9b1e8c5c31e4efed45007db8715a
2020-10 134372 9c65599b32eb9439f6ee80dcc052c111c9d1eea2fc64f858a2b78d47a516b62c
2020-11 135543 3d5347a1174a5f641220d589877a1104241eadac7ee4a459a6b6b269329961ec
2020-12 140403 5790ffe90d9808ed526b274f78f3534f7516f38d2dab69184a4d26f0846dab4a
2021-01 147930 8949195778e2b05370e9082dc60c8f7a9c83631252eb9491c3c3c84b07c0bec7
2021-02 132702 779cc2fbd39b028049c038233b9d3c1fcfa41ea9d1c9883f33dbf7ccc3dbc847
2021-03 145442 26b21140c3dc70d0df78db60ca98ab1be8d5a874eefc74c72b037f720167d0c4
2021-04 142562 60b7d0bfbed9bf1bbf9554dcf08f9c676740ef7161fddcc0fa408846a8072878
2021-05 151239 77c8ca3914321c8e59c34ba7d23a3c7d63f5e83c219e55c767ce9953022dcbf2
2021-06 144396 913546ade2f9425e89989e839ca3d3d14ac29838eb83e2fc735ea2438e2eb141
2021-07 147576 c5c52ba14f8964e3669c7c147358981b2d31e0b7982b0567f1ffc24ec857831d
2021-08 148269 95981cb8a9dda8d51be3a0d323d8d89ee4410f6e4ee3ea74e41d54b8152770b0
2021-09 143558 7e9db70488fe7324c7c58a905638bf81437f11c61018238190ca6723a828e9e9
2021-10 147264 755a29a1a30d7c18f6932a5ceb16288a61968fb2e1ada5611b58c5aad46947da
2021-11 142393 016ce492025483e69485963f4d503ef0b04b7d961f2c89f2fd455d6bb15169fc
2021-12 147346 88eda6c9262c4322022ed9017232756e9ba0aca6a3d4d34c23850da6f241812d
2022-01 146670 f34e867abd33f17c4c9722338d1e6098da86ceb1ed7e68da704de4a1a6fc0b62
2022-02 133502 c4e6259d3d5bab4e1d2349c42d6ac0af6514237b55683a36364672b9be5ec77e
2022-03 145963 763c04742dd6d47f2c01b3215bededcf606c07e7df0af78c341fe9590c5d7d65
2022-04 140578 cbab8ad431d7c56272aee8eb21be74c33933e63aebeb45fdc0a51d71e3342a29
2022-05 146729 89f651e2e396166ab54a66e53fab3061eb82f7c1bdd33352752c9956da586aae
2022-06 143420 14a2d341f726acda252f3cd17b20a21bc75b8566fe5a4d060afbc3c763922dd6
2022-07 148525 c248a49cae33740d26b9ba7f3828630fdf0428ad36c68c8752c276e11f4146d0
2022-08 149065 6a9e64b652806493ec753eec55780cad6420e8fd0daf007778641368d1d4ccc9
2022-09 143819 e3c24622eff11720bd241a37a09eee904424d5f095bed163803faaec1f8094b5
2022-10 145390 8406a50b9db5e1b2c2753e8496372f9199193041c698aea959faf40e7786fcba
2022-11 142474 353bbe11f3aa0dbcd0772c78232e2ec104b02d105ea4173e1f619eed943b5971
2022-12 142432 d311ac52d3a542b126e1b6574498609c32c5f0adf566d9f6a5b69c0b72f5a059
2023-01 144355 4b94b8078f553d56986966a816ab1888b57f1c4ac4be9385aa8eb4a0f5d0b5bf
2023-02 131348 181f161c13de3e1918f987845d0d7a3e698634d98e5ca83d2a46baaa8602feba
2023-03 146259 1402dfca8c6b948335ab7500cae23093e734a112c11474fab8f10bc93bdc07e9
2023-04 140454 55fc2dcc0749ab4b21d12aa9f8d08148a148dc520fc0cf430409189ade9d26c1
2023-05 143791 3b28964792ad73c04a2c95a40704b426b1ebb2d90e215531406d7b029f6b5c3c
2023-06 139195 14cf1b27bb9325e34df4dd0cb2d2b05ae63a6d5706dbf5e0cb6b8f7e92e4cbe9
2023-07 141673 7a9c96acb0a88270fd79f7ac5b154ba34467d33c600bec63438bbefaf13e1660
2023-08 139636 b8e1882d9bf4ca6755794b20e8631fe2f030a05e252d0c94d14d4f0638aa33bf
2023-09 135001 a4f6804bd2edb66ff385d70a029a52447e68f31d94cccc803aafe34bb537d8ce
2023-10 142253 ecd769121c93962daf9cd5ebfc251e44466db72cf9e1487ce343888056dfadd4
2023-11 140061 cd0ddd41ffd597a7c886cc84406c7e12d8de1d1a330680e9f47fe50f474f46ec
2023-12 145642 8df8f98f81eda3ffc0a3514d9b643c0701c433fb2ee2241dac4e04abe6d312c1
2024-01 145864 297428b35c676c697975fb7e9e9d3ca4c00f89ac7796df5560854822764b0d1c
2024-02 136856 ace924d4afcd55ee43df9ed33423196099ffa83df6043c1310a110df0b3752d5
2024-03 148814 9f3b2fc59cc0e30fe2baf0d27dd1f561672f1daf9575b0e7b24fab22e0231734
2024-04 143276 e9c10a021e622dd6728b6114dab2c3549e3d52d7d75ca9aea4530cf8e1313413
2024-05 147146 b29d1019e7c8e01eaf9ef096b7e85932918ec652e7b67afeee86e877de6453e6
2024-06 140804 8185a2fec997ba390b15af9c10bfcd1373c9e2cea18eec0e1a24f2380e99de36
2024-07 146832 c2fded10ec36eddc4e87df6850c87d7e0d2d8b21992eb6ab693ee7913e3dd426
2024-08 147025 9dbda411a4624f5546de5f42c7f49fdc50e91878d59fcd1f0cf331cb42f8a3d8
2024-09 141102 57e07af5a0862da969e4b69e8ea0f9d303a7fb691e3b75280ed4e919aa09001a
2024-10 145396 43e59e7052b1851de4718a041695d437b7d1839382db260002c5c184823dbf95
2024-11 144492 f44d3cbcc68e41841d473bcd04394b3479fa0ebbe7390395294f1fd177f1420c
2024-12 149154 9a6a745d78d3820463c93eb39e8d566f399cd6632facc5331333d8820c1ee16c
2025-01 148237 e4583eaeb9f60a36f51edc0c420c5dae46ada08a95a2e187cc37a6d4ca01da2c
2025-02 134720 0ffea7062a8ddcce2cc352a37f0329cdb172cab2128da90f00d4e4faa276e70b
2025-03 148026 b85a8fdf1e969d04b4035672b2f3e04e42dfbadf2697e103f1ce8556c9df33ba
2025-04 143377 e0425f5d963857b2a66ed2a5a8da635182633a33d8388c723fe9e255ae9e783a
2025-05 149665 08a8b62945c67b1c6cb7852290865421033e6b629585d222d0120927938b3c0e
2025-06 144041 9cf0b46281a62106d755ca9ee79b91b456dd71fad45f9e63d967f1e59fe44955
2025-07 150134 474a1539ea3341ecd1225144d447a0e465a5bdf104a773d1466b2a69b9b285a9
2025-08 151325 22be96c56c387830ba231b125faef3d5dca790d5bba400be1c7943e76828859f
2025-09 143942 a13d3ec67f1d3a3a0f64958c0ebf44408f586c0763b98ad61d5a053b38e4140b
2025-10 150491 791ea1d15568f9654251e133166b5811ed9dd2a870d0430a1f770ae1d4be9634
2025-11 145159 c990b42346cfa801272495c3eab589298df0f53df7bf503b64c6407c8148e87e
2025-12 147405 976ec3149859d3dfcb1fad77e61765fa54e515b16191c0acc068c68a8410f344
2026-01 147313 447a9db9356fac7d162cf485d5ac4488a587dc053ac0a59f35f24cae84e6403d
2026-02 135346 71de116aeb4643bad5eba4537673f1b1aea22f33064780bf6fa636429f63415a
2026-03 148329 8070870b512ab7c312329a7fc1a45217fc7aff5ed7bbb4f805d96caf7c99fd5d
2026-04 141901 d9974b77eb5b1b37c1b6b82f064a4edbb8c0b2a0531fbee487e3a34e519da6be
2026-05-01 5169 4b4b97264ef96845bfcb510e6ea5c9893dc61476929a05bff88d3f33da41f5a8
2026-05-02 4942 adf42bd9c4f54427b85f6faff2aa53a9b1e1632443d11d92bbbb7f41dfbc5370
2026-05-03 5044 853e4d9ab4c15a7b7032bb72bd1c62efb7b68e322dfac86ed791af59fc861c09
2026-05-04 5256 71972228aab98c9f2f8ff7988165c7e5e4948d64711cb2672c323f805cd70b99
"""),
    "btc-15m": Source("spot/{span}/klines/BTCUSDT/15m/BTCUSDT-15m-{day}.zip", 15, """
2026-04-29 5711 496a0b31370c972616e67d02fe065701ceb03645f8b5d4d09f56c88ef3a7d30d
2026-04-30 5624 7a89009321f9cb3277eaa88422aad9042f744e034f358cd64d478681a99ca159
2026-05-01 5628 f6fcb82faabf76e5059c6f5be6fcdf3e980f07b5d5a56cf306ff4e01fd53b095
2026-05-02 5448 9834a1fff6e9cb246949c2c22644c1e9153d58d82eff41f3e34505412fa4d5cd
2026-05-03 5505 0f7b0691ad6fc4d0fbb777d2d83e80035503af9fb51678ff8c39ff2e950cd839
2026-05-04 5714 1b57b49368c1a14298ae16af42c107524b80d879b930f2c20da0b0067c20c5e7
2026-05-05 5650 f9a2e37dfbc78f3db4a88cb17da5a5493416b29ee54085fbce1578773ce8d3a4
2026-05-06 5646 6d67b5d428c97f52fe855ec75cbb1b05cd2f94141a385a2537a7239cc310e8a5
"""),
    "btc-1h": Source("spot/{span}/klines/BTCUSDT/1h/BTCUSDT-1h-{day}.zip", 60, """
2024-01 43482 cf873a185bd5b24b8e00034e49583fcb49928e0c3a45c6fc27a632a683655417
2024-02 40711 b83aa7319ef1d4baa7b923c0fe802b88dfaf241c7456af295f1f656a24379b33
2024-03-01 1576 5499d8bd3fe49ad5f163d9263a57908ea26b333a21a880f368a4624b3bd714bc
"""),
    "btc-4h": Source("spot/{span}/klines/BTCUSDT/4h/BTCUSDT-4h-{day}.zip", 240, """
2025-10 12110 52fa43b08d5a311b58b08392e6eae3f47307735d47f674c4adffa668d7435be6
2025-11 11699 8849aa7650fd23404eca0e4c94c4b35f9ec0cfc021d57343894fa3278a3dd924
2025-12 11929 82cee38a000ec6ef86f5f3bfda696ba5699f9872113dc2d38f387a266ab3b8fd
2026-01 11897 c47144ee6a4480948998fafed8c93e65f6ee826725249da4c5ef595e563b803a
2026-02 10881 e9586ece8bda27088cf065d7e31371a958aada0e7d607a40bc94149014534730
2026-03 12014 961c94959dcba32999e17554e9c1ff30e6c9cded337d047c529ea6480f455e23
2026-04 11495 e0e1df46cd895c85e73c3206313a32129182b383839cb80f7f20f9b60dc5c587
2026-05 11810 d753d0afb14966cc871aed382750a043ab012ef05becfbf730668f28961b8403
2026-06 11462 96057f68cb174c79a14d5bb142f8fb4a679698fabbfb861d89247b948493d292
2026-07 11743 2c2f2e3eab14ff8b1d692119e824c3bb20496e87bd2625cfef25a93f7be50d0f
2026-08 11659 5779f1b751af187bcdb69fc3e901137dc57c1d2b16ff0ce85bcb350a254fdfe6
2026-09 11358 4a34f62c260c90d2a77461c8b0adff6e7cd6e0b31dfe2397e5229c3f18e4f9af
2026-10-01 538 732fbb0b0923800e58d56c74f41c3273ac36d6b401ae4367bba44cf191c37289
2026-10-02 539 efb6d54d761c6e9b78e6e87cc8a9b6bb675e57e6f2d5cbbdfa04f8a7895053f9
2026-10-03 523 86276a162b667318dbc6042b52b000614f602db4ba96d20d7f62e6c6b97e7b8c
"""),
}

TARGETS = (
    Target("ohlcv_ETH-USDT-USDT_1m.csv", "eth-1m", "2020-01-01 00:00", "2026-05-04 15:14", 3334515, False,
           "451b10bb378b65d993a6b523434930aae0f1eb677713b078da0e52f63288a8ed",
           "ETH/USDT futures, 1 minute, 1 January 2020 to 4 May 2026"),
    Target("ETHUSDT_15.csv", "eth-15m", "2024-10-19 21:00", "2026-05-04 15:00", 53929, False,
           "50c39ba77ec199d6479dbb43c1c692575ac65b18f5cf12a40faf76666dd65860",
           "ETH/USDT futures, 15 minutes, 19 October 2024 to 4 May 2026", ends="\r\n"),
    Target("042_prices.csv", "eth-15m", "2020-01-01 00:00", "2026-04-01 00:00", 219073, False,
           "e3343383327dab0fb93a6294ac112235672ed125b6f451ae11481b5eb508a560",
           "ETH/USDT futures, 15 minutes, 1 January 2020 to 1 April 2026"),
    Target("corpus_ohlcv_ETH-USDT-USDT_1m_sample.csv", "eth-1m", "2020-01-01 00:00", "2020-01-01 04:15", 256, False,
           "8ba4db0c669e47c11746361586cef8bce6371eeeab5af5e351107bd69451c6af",
           "ETH/USDT futures, 1 minute, the first 256 of 2020"),
    Target("btcusdt_15m_7d.csv", "btc-15m", "2026-04-29 18:15", "2026-05-06 18:00", 672, True,
           "02c96b8daf8a6fee3c7c0c9a03406fecb21fb8d8f57eb687a292f59b814e13af",
           "BTC/USDT, 15 minutes, 29 April to 6 May 2026"),
    Target("binance_btcusdt_1h_2024_jan_feb.csv", "btc-1h", "2024-01-01 00:00", "2024-03-01 00:00", 1441, True,
           "46306ea9a90a6df0f1d2e18f29d929a1e36caaacc8536310503136e8cfdababf",
           "BTC/USDT, 1 hour, January and February 2024"),
    Target("btc60_bars.csv", "btc-1h", "2024-01-01 00:00", "2024-03-01 00:00", 1441, False,
           "ec711e3df42852c33d5a12be56258add6a1851767cdc028bfb9e6c4f338b9c82",
           "the same without the zeros at the end of the numbers"),
    Target("btcusdt-4h-2188.csv", "btc-4h", "2025-10-04 00:00", "2026-10-03 12:00", 2188, True,
           "92210de855452cf82ad7d1be6c47ef68948fbbee94929df11d991c4d54ad91c6",
           "BTC/USDT, 4 hours, 4 October 2025 to 3 October 2026"),
)

# In these minutes the exchange's minute files lack trades that its files of single trades have, so the bars are made out of those.
MADE_OF_TRADES = {"eth-1m": ("eth-trades", (
    ("2024-10-28 20:00", "2024-10-28 21:14"),
    ("2025-01-14 13:31", "2025-01-14 13:34"),
    ("2025-01-14 15:00", "2025-01-14 15:02"),
    ("2025-01-29 01:22", "2025-01-29 01:35"),
    ("2025-01-29 01:37", "2025-01-29 01:37"),
    ("2025-01-29 02:40", "2025-01-29 02:44"),
))}
# In these two the exchange's own chart data ended early, at the trade with this number.
LAST_TRADE = {"2024-10-28 20:43": 4560076972, "2024-10-28 21:14": 4560110134}


class Stop(Exception):
    """The run ends here; the text is for the reader."""


class Unloaded(Exception):
    """One file couldn't be had; the text says why."""


class Piece(NamedTuple):
    """One file of the archive."""
    source: str
    day: str
    size: int
    sha256: str

    @property
    def url(self) -> str:
        span = "monthly" if len(self.day) == 7 else "daily"
        return ARCHIVE + SOURCES[self.source].path.format(span=span, day=self.day)

    @property
    def name(self) -> str:
        return self.url.rsplit("/", 1)[1]

    @property
    def words(self) -> str:
        year, month, *day = self.day.split("-")
        return " ".join([str(int(d)) for d in day] + [MONTHS[int(month) - 1], year])

    @property
    def begin(self) -> int:
        return ms((self.day + "-01")[:10] + " 00:00")


def pieces_of(source: str, first: int, last: int) -> list[Piece]:
    """The archive's files that hold the bars from first to last."""
    lines = (line.split() for line in SOURCES[source].files.strip().splitlines())
    every = [Piece(source, day, int(size), sha256) for day, size, sha256 in lines]
    ends = [p.begin for p in every[1:]] + [last + 1]
    return [p for p, end in zip(every, ends) if p.begin <= last and end > first]


def trades_for(source: str, first: int, last: int) -> list[Piece]:
    """The files of single trades that some of the bars from first to last are made of."""
    name, spans = MADE_OF_TRADES.get(source, ("", ()))
    days = {a[:10] for a, b in spans if ms(a) <= last and ms(b) >= first}
    lines = (line.split() for line in SOURCES[name].files.strip().splitlines()) if days else ()
    return [Piece(name, day, int(size), sha256) for day, size, sha256 in lines if day in days]


def ms(when: str) -> int:
    return int(datetime.strptime(when, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp()) * 1000


def words(stamp: int) -> str:
    at = datetime(1970, 1, 1) + timedelta(milliseconds=stamp)
    return f"{at.day} {MONTHS[at.month - 1]} {at.year}, {at:%H:%M} UTC"


def megabytes(size: float) -> str:
    return f"{size / 1e6:,.0f} MB" if size >= 1e6 else f"{max(size, 1000) / 1e3:,.0f} KB"


def sum_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def is_right(path: Path, size: int | None, sha256: str) -> bool:
    return path.is_file() and size in (None, path.stat().st_size) and sum_of(path) == sha256


def is_pointer(path: Path) -> bool:
    """A few lines that Git LFS leaves in a file's place when it hasn't loaded it: no prices, nobody's work."""
    with open(path, "rb") as f:
        return f.read(40).startswith(b"version https://git-lfs.github.com/spec")


# --- loading ---------------------------------------------------------------------------------------


quiet_until = 0.0  # nobody asks before this time (time.monotonic): the exchange has asked for a pause


def answer(url: str) -> bytes:
    """What the archive sends for this address, in four tries. A pause that the exchange asks for holds for all loaders."""
    global quiet_until
    reason = broken = ""
    for pause in (0, 2, 5, 13):
        time.sleep(max(pause, quiet_until - time.monotonic()))
        try:
            with urllib.request.urlopen(url, timeout=60) as reply:
                return reply.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 451):
                raise Stop(f"{HOST} doesn't serve this computer (it answered {exc.code}). That is the exchange's decision, "
                           "often by country. Nothing was built.") from exc
            if exc.code == 404:
                raise Unloaded("the exchange doesn't have this file") from exc
            reason, broken = f"the exchange answered {exc.code}", ""
            if exc.code in (429, 503):
                named = (exc.headers.get("Retry-After") if exc.headers else "") or ""
                quiet_until = max(quiet_until, time.monotonic() + min(int(named) if named.isdigit() else 30, 300))
                reason = "the exchange asks for a pause, too many requests at once"
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            cause = getattr(exc, "reason", exc)
            if isinstance(cause, ssl.SSLCertVerificationError):
                raise Stop(f"this Python can't check the certificate of {HOST}. On a Mac with Python from python.org, run "
                           "\"Install Certificates.command\" in its folder under Applications once, then this command again.") from exc
            broken = str(cause)
    if broken:
        raise Stop(f"no connection to {HOST} ({broken}). Nothing is lost. Run the command again when the network is back, it goes on from there.")
    raise Unloaded(reason)


def each(work, pieces: list[Piece], say) -> list[tuple[Piece, object]]:
    """Do work for all pieces, four at a time; give back what came out, an Unloaded in its place."""
    out = []
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        jobs = {pool.submit(work, piece): piece for piece in pieces}
        try:
            for job in concurrent.futures.as_completed(jobs):
                try:
                    out.append((jobs[job], job.result()))
                except Unloaded as exc:
                    out.append((jobs[job], exc))
                say(jobs[job], len(out))
        except BaseException:
            for job in jobs:
                job.cancel()
            raise
    return sorted(out, key=lambda x: pieces.index(x[0]))


def published(piece: Piece) -> str:
    """The sum that the exchange publishes beside the file."""
    return (answer(piece.url + ".CHECKSUM").decode("ascii", "replace").split() or [""])[0].lower()


def bring(piece: Piece, store: Path) -> None:
    """Load one file. It gets its name only when its sum is right."""
    for _ in range(3):
        data = answer(piece.url)
        if hashlib.sha256(data).hexdigest() == piece.sha256:
            part = store / (piece.name + ".part")
            part.write_bytes(data)
            os.replace(part, store / piece.name)
            return
    raise Unloaded("it arrived damaged three times")


def load(pieces: list[Piece], store: Path) -> None:
    """Bring every file that isn't here yet. The published sums come first: a change is known before anything large is loaded."""
    missing = [p for p in pieces if not is_right(store / p.name, p.size, p.sha256)]
    if not missing:
        return
    total = sum(p.size for p in missing)
    done = 0

    def say(piece: Piece, count: int) -> None:
        nonlocal done
        done += piece.size
        if sys.stdout.isatty():
            print(f"\r  {count} of {len(missing)} files, {megabytes(done)} of {megabytes(total)} ", end="", flush=True)

    sums = each(published, missing, lambda piece, count: None)
    lost = [(p, r) for p, r in sums if isinstance(r, Unloaded)]
    if len(lost) == len(missing):
        raise Stop(f"{HOST} gives no file: {lost[0][1]}. Nothing is lost. Run the command again later, it goes on from there.")
    changed = [p for p, r in sums if not isinstance(r, Unloaded) and r != p.sha256]
    if changed:
        raise Stop("the exchange has another file for " + ", ".join(p.words for p in changed) + " than the one this was tested with. "
                   "Nothing was built.\n" + "\n".join(f"  {p.url}" for p in changed))
    known = [p for p, r in sums if r == p.sha256]
    lost += [(p, r) for p, r in each(lambda p: bring(p, store), known, say) if isinstance(r, Unloaded)]
    if sys.stdout.isatty():
        print()
    if lost:
        raise Stop("\n".join(f"{p.words} couldn't be loaded: {r}." for p, r in lost) + "\nRun the command again, it goes on from there.")
    print(f"  Loaded: {len(missing)} files, {megabytes(total)}, each with the sum that the exchange publishes.", flush=True)


# --- building --------------------------------------------------------------------------------------


def rows(path: Path) -> Iterator[tuple[int, list[str]]]:
    """The bars of one file of the archive: the time in milliseconds; open, high, low, close, volume as written there."""
    with zipfile.ZipFile(path) as z, z.open(z.namelist()[0]) as raw:
        for line in io.TextIOWrapper(raw, "utf-8"):
            cell = line.split(",", 6)
            if cell[0].isdigit():  # the newer files begin with a line of names
                stamp = int(cell[0])
                yield (stamp // 1000 if stamp > 10**14 else stamp), cell[1:6]  # spot files count in millionths of a second since 2025


def made_of_trades(source: str, trades: list[Piece], store: Path) -> dict[int, list[str]]:
    """The bars named in MADE_OF_TRADES: the first price, the highest, the lowest, the last, and the sum of the sizes."""
    step, bars = SOURCES[source].minutes * MINUTE, {}
    ends = {ms(when): number for when, number in LAST_TRADE.items()}
    for piece in trades:
        spans = [(ms(a), ms(b) + step) for a, b in MADE_OF_TRADES[source][1] if a.startswith(piece.day)]
        begin, end = str(min(a for a, _ in spans)), str(max(b for _, b in spans))
        with zipfile.ZipFile(store / piece.name) as z, z.open(z.namelist()[0]) as raw:
            for line in io.TextIOWrapper(raw, "ascii"):
                cell = line.split(",", 5)  # number, price, size, value, time, side
                if begin <= cell[4] < end and any(a <= int(cell[4]) < b for a, b in spans):
                    stamp, price, size = int(cell[4]) // step * step, Decimal(cell[1]), Decimal(cell[2])
                    if stamp not in ends or int(cell[0]) <= ends[stamp]:
                        bar = bars.setdefault(stamp, [price, price, price, price, Decimal(0)])
                        bar[1:] = max(bar[1], price), min(bar[2], price), price, bar[4] + size
    return {stamp: [format(x, "f") for x in bar] for stamp, bar in bars.items()}


def plain(number: str) -> str:
    return number.rstrip("0").rstrip(".") if "." in number else number


class Builder:
    """Writes one finished file out of the bars that come by, in order."""

    def __init__(self, want: Target, folder: Path):
        self.want, self.final, self.part = want, folder / want.name, folder / f"{want.name}.{os.getpid()}.part"
        self.first, self.last, self.count = ms(want.first), ms(want.last), 0
        self.out = open(self.part, "x", encoding="ascii", newline="\n")
        self.out.write("timestamp,open,high,low,close,volume" + want.ends)

    def take(self, stamp: int, cells: list[str]) -> None:
        if self.first <= stamp <= self.last:
            self.out.write(f"{stamp}," + ",".join(cells if self.want.as_written else map(plain, cells)) + self.want.ends)
            self.count += 1

    def finish(self) -> None:
        self.out.close()
        if (self.count, sum_of(self.part)) != (self.want.bars, self.want.sha256):
            raise Stop(f"{self.want.name} came out otherwise than it should ({self.count:,} bars, {self.want.bars:,} expected). "
                       "It wasn't kept. Please tell us: https://github.com/pineforge-4pass/pineforge-engine/issues")

    def drop(self) -> None:
        self.out.close()
        if self.part.exists():
            self.part.unlink()


def build(targets: list[Target], pieces: list[Piece], trades: list[Piece], folder: Path, store: Path) -> None:
    """Make all files of one source in one pass. They get their names only when every one of them is right."""
    step = SOURCES[targets[0].source].minutes * MINUTE
    made = made_of_trades(targets[0].source, trades, store)
    builders = [Builder(t, folder) for t in targets]
    try:
        due = pieces[0].begin
        for piece in pieces:
            for stamp, cells in rows(store / piece.name):
                if stamp != due:
                    raise Stop(f"in the exchange's file for {piece.words} the bar of {words(due)} is missing. Nothing was built.")
                due += step
                for b in builders:
                    b.take(stamp, made.get(stamp, cells))
        for b in builders:
            b.finish()
        for b in builders:
            os.replace(b.part, b.final)
    finally:
        for b in builders:
            b.drop()


# --- the command ------------------------------------------------------------------------------------


def choose(names: list[str]) -> list[Target]:
    known = {t.name: t for t in TARGETS}
    for name in names:
        if name not in known:
            raise Stop(f"there is no file {name} here. There are: " + ", ".join(known))
    return [t for t in TARGETS if not names or t.name in names]


def run(folder: Path, names: list[str]) -> None:
    store = folder / "archive"
    targets = choose(names)
    todo = []
    for t in targets:
        path = folder / t.name
        if is_right(path, None, t.sha256):
            continue
        if path.exists() and not (path.is_file() and is_pointer(path)):
            raise Stop(f"{path} is there already and is another file. It wasn't touched. Move it away, or name another folder.")
        todo.append(t)
    if todo:
        jobs = []
        for source in dict.fromkeys(t.source for t in todo):
            wanted = [t for t in todo if t.source == source]
            first, last = min(ms(t.first) for t in wanted), max(ms(t.last) for t in wanted)
            jobs.append((wanted, pieces_of(source, first, last), trades_for(source, first, last)))
        pieces = [p for _, bars, trades in jobs for p in bars + trades]
        missing = [p for p in pieces if not is_right(store / p.name, p.size, p.sha256)]
        size = sum(p.size for p in missing)
        room = size + sum(t.bars * 60 for t in todo)
        if missing:
            print(f"Loads prices from Binance's public archive ({HOST}) to this computer: {len(missing)} file{'s' * (len(missing) > 1)}, "
                  f"{megabytes(size)}, {about(size / 3e6 + len(missing) / 8)} on an ordinary line.")
            print(f"Your download and use of it are governed by Binance's own terms: {TERMS}", flush=True)
        folder.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(folder).free
        if free < room:
            raise Stop(f"there isn't enough room on the disk: {megabytes(room)} are needed in {folder}, {megabytes(free)} are free. Nothing was loaded.")
        store.mkdir(exist_ok=True)
        if not (store / ".gitignore").exists():
            (store / ".gitignore").write_text("*\n")  # inside a checkout: git doesn't see this folder
        load(pieces, store)
        print(f"  Building {len(todo)} file{'s' * (len(todo) > 1)}, {about(sum(t.bars for t in todo) / 300_000)}.", flush=True)
        for wanted, bars, trades in jobs:
            build(wanted, bars, trades, folder, store)
    print(f"\nIn {folder} now, every file as expected:")
    for t in targets:
        print(f"  {t.name:<44} {t.bars:>9,} bars  {megabytes((folder / t.name).stat().st_size):>7}  {t.what}")
    if store.is_dir():
        kept = sum(f.stat().st_size for f in store.iterdir())
        print(f"The exchange's own files stay in {store} ({megabytes(kept)}). Nothing needs them any more; you can delete them.")


def about(seconds: float) -> str:
    return "a few seconds" if seconds < 20 else f"about {round(seconds / 60) or 1} minute{'s' * (round(seconds / 60) > 1)}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", nargs="?", help="where the files go; made if it isn't there")
    parser.add_argument("file", nargs="*", help="only these files")
    parser.add_argument("--list", action="store_true", help="show the files that can be built, and end")
    args = parser.parse_args(argv)
    if args.list or not args.folder:
        print("Files that this script builds:")
        for t in TARGETS:
            print(f"  {t.name:<44} {t.bars:>9,} bars  {t.what}")
        print(f"Build them all: python3 {sys.argv[0]} prices")
        return 0
    try:
        run(Path(args.folder), args.file)
        return 0
    except Stop as exc:
        print(f"\nSTOPPED: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped by you. Run the command again, it goes on from there.", file=sys.stderr)
        return 130
    except OSError as exc:
        full = exc.errno == errno.ENOSPC
        print("\nSTOPPED: " + ("the disk is full. Make room and run" if full else f"{exc.strerror}: {exc.filename}. Run")
              + " the command again, it goes on from there.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
