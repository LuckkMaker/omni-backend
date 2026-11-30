# pyOCD debugger
# Copyright (c) 2026 OMNI Link
# SPDX-License-Identifier: Apache-2.0
#
# Flash algorithms generated from the STM32G4xx DFP 2.2.0 FLMs
# (STM32G43x-4x_128 / STM32G47x-8x_128 / _256 / _512) using
# tools/generate_flash_algo.py. G4 flash uses uniform 2KB sectors and 1KB pages.
#
# Built-in coverage: STM32G431/G441 (128KB) and G473/G474/G483/G484
# (128/256/512KB). Other G4 variants stay available through Pack import.

from ....coresight.coresight_target import CoreSightTarget
from ....core.memory_map import (FlashRegion, RamRegion, MemoryMap)
from ....debug.svd.loader import SVDFile

CHIP_ERASE_WEIGHT = 15.0


class DBGMCU:
    """STM32G4 DBGMCU 调试冻结寄存器（RM0440）。"""

    CR = 0xE0042004
    CR_VALUE = 0x7  # DBG_SLEEP | DBG_STOP | DBG_STANDBY

    APB1L_FZ = 0xE0042008
    # TIM2-7 | RTC | WWDG | IWDG | I2C1-3 | LPTIM1
    APB1L_FZ_VALUE = 0xC0601C3F

    APB1H_FZ = 0xE004200C
    APB1H_FZ_VALUE = 0x00000002  # I2C4

    APB2_FZ = 0xE0042010
    # TIM1/8/15/16/17/20 | HRTIM1-4
    APB2_FZ_VALUE = 0x3C172800

_FLASH_ALGO_BASE = {
    'load_address' : 0x20000000,
    # Flash algorithm as a hex string
    'instructions': [
    0xe7fdbe00,
    0x4d60b570, 0x60a9495e, 0x60a9495f, 0x03c96929, 0x4e5ed4fc, 0x6030444e, 0x8800485d, 0x09800400,
    0x08406070, 0xf00060b0, 0xf44ff896, 0x28016400, 0xf000d104, 0x2801f89f, 0x0064d000, 0x6a2860f4,
    0xd40803c0, 0xf2454853, 0x60015155, 0x60412106, 0x71fff640, 0x20006081, 0x484abd70, 0xf0416941,
    0x61414100, 0x8f4ff3bf, 0x47702000, 0x47702001, 0x49494844, 0x13c16101, 0x69416141, 0x3180f441,
    0xf3bf6141, 0x69018f4f, 0xd4fc03c9, 0x47702000, 0x4605b570, 0xf85ff000, 0x28014e3c, 0xd10a444e,
    0xf868f000, 0xd1062801, 0x683068b1, 0x42a94401, 0x2401d801, 0x2400e000, 0xf84df000, 0xd01b2801,
    0x1e406870, 0x0ae84005, 0x4a33492e, 0x2302610a, 0x00c0eb03, 0x20c4ea40, 0x69486148, 0x3080f440,
    0xf3bf6148, 0x69088f4f, 0xd4fc03c0, 0x40106908, 0x610ad001, 0xbd702001, 0xf83cf000, 0xd0042801,
    0x1e406870, 0x0b284005, 0x68b0e7de, 0xb530e7d9, 0x1dc94b1c, 0xf0214d20, 0x611d0107, 0x615c2401,
    0x6814e011, 0x68546004, 0xf3bf6044, 0x691c8f4f, 0xd4fc03e4, 0x422c691c, 0x611dd002, 0xbd302001,
    0x39083008, 0x29003208, 0x6958d1eb, 0x0001f020, 0x20006158, 0x4811bd30, 0xf3c06800, 0xf5b0000b,
    0xd0056f8d, 0x6080f5a0, 0xd0013879, 0x47702001, 0x47702000, 0x6a004803, 0x5080f3c0, 0x00004770,
    0x45670123, 0x40022000, 0xcdef89ab, 0x00000004, 0x1fff75e0, 0x40003000, 0x000143fa, 0xe0042000,
    0x00000000, 0x00000000, 0x00000000, 0x00000000, 0x00000000
    ],
    # Relative function addresses
    'pc_init': 0x20000005,
    'pc_unInit': 0x2000005f,
    'pc_program_page': 0x20000113,
    'pc_erase_sector': 0x20000095,
    'pc_eraseAll': 0x20000075,
    'static_base' : 0x20000000 + 0x00000004 + 0x000001a0,
    'begin_stack' : 0x200019c0,
    'end_stack' : 0x200009c0,
    'page_size' : 0x400,
    'analyzer_supported' : False,
    'analyzer_address' : 0x00000000,
    # Enable double buffering
    'page_buffers' : [
        0x200001c0,
        0x200005c0
    ],
    'min_program_length' : 0x400,
    # Relative region addresses and sizes
    'ro_start': 0x4,
    'ro_size': 0x1a0,
    'rw_start': 0x1a4,
    'rw_size': 0x14,
    'zi_start': 0x1b8,
    'zi_size': 0x0,
    # Flash information
    'flash_start': 0x8000000,
    'flash_size': 0x20000,
    'sector_sizes': (
        (0x0, 0x800),
    )
}


def _flash_algo(flash_size):
    """返回指定容量对应的 Flash 算法描述（指令与 G4 全系一致）。"""
    algo = dict(_FLASH_ALGO_BASE)
    algo["flash_size"] = flash_size
    return algo


FLASH_ALGO_128 = _flash_algo(0x20000)
FLASH_ALGO_256 = _flash_algo(0x40000)
FLASH_ALGO_512 = _flash_algo(0x80000)


class _STM32G4Target(CoreSightTarget):
    """STM32G4 通用目标：单 Bank、2KB 扇区、1KB 页。"""

    FLASH_ALGO = None
    FLASH_SIZE = 0
    RAM_SIZE = 0
    SVD_NAME = None

    def __init__(self, session):
        flash = FlashRegion(
            name="flash",
            start=0x08000000,
            length=self.FLASH_SIZE,
            sector_size=0x800,
            page_size=0x400,
            is_boot_memory=True,
            erase_all_weight=CHIP_ERASE_WEIGHT,
            algo=self.FLASH_ALGO,
        )
        ram = RamRegion(name="ram", start=0x20000000, length=self.RAM_SIZE)
        super().__init__(session, MemoryMap(flash, ram))
        if self.SVD_NAME:
            self._svd_location = SVDFile.from_builtin(self.SVD_NAME)

    def post_connect_hook(self):
        # 低功耗下保持调试时钟，并在内核 halt 时冻结看门狗/定时器
        self.write32(DBGMCU.CR, DBGMCU.CR_VALUE)
        self.write32(DBGMCU.APB1L_FZ, DBGMCU.APB1L_FZ_VALUE)
        self.write32(DBGMCU.APB1H_FZ, DBGMCU.APB1H_FZ_VALUE)
        self.write32(DBGMCU.APB2_FZ, DBGMCU.APB2_FZ_VALUE)


class STM32G431x8(_STM32G4Target):
    """STM32G431x8: 128KB Flash, 32KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_128
    FLASH_SIZE = 0x20000
    RAM_SIZE = 0x8000
    SVD_NAME = "STM32G431.svd"


class STM32G431x8Z(_STM32G4Target):
    """STM32G431x8Z: 112KB Flash, 32KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_128
    FLASH_SIZE = 0x1C000
    RAM_SIZE = 0x8000
    SVD_NAME = "STM32G431.svd"


class STM32G441x8(_STM32G4Target):
    """STM32G441x8: 128KB Flash, 32KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_128
    FLASH_SIZE = 0x20000
    RAM_SIZE = 0x8000
    SVD_NAME = "STM32G441.svd"


class STM32G473xB(_STM32G4Target):
    """STM32G473xB: 128KB Flash, 128KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_128
    FLASH_SIZE = 0x20000
    RAM_SIZE = 0x20000
    SVD_NAME = "STM32G473.svd"


class STM32G473xC(_STM32G4Target):
    """STM32G473xC: 256KB Flash, 128KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_256
    FLASH_SIZE = 0x40000
    RAM_SIZE = 0x20000
    SVD_NAME = "STM32G473.svd"


class STM32G473xE(_STM32G4Target):
    """STM32G473xE: 512KB Flash, 128KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_512
    FLASH_SIZE = 0x80000
    RAM_SIZE = 0x20000
    SVD_NAME = "STM32G473.svd"


class STM32G474xB(_STM32G4Target):
    """STM32G474xB: 128KB Flash, 128KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_128
    FLASH_SIZE = 0x20000
    RAM_SIZE = 0x20000
    SVD_NAME = "STM32G474.svd"


class STM32G474xC(_STM32G4Target):
    """STM32G474xC: 256KB Flash, 128KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_256
    FLASH_SIZE = 0x40000
    RAM_SIZE = 0x20000
    SVD_NAME = "STM32G474.svd"


class STM32G474xE(_STM32G4Target):
    """STM32G474xE: 512KB Flash, 128KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_512
    FLASH_SIZE = 0x80000
    RAM_SIZE = 0x20000
    SVD_NAME = "STM32G474.svd"


class STM32G483xE(_STM32G4Target):
    """STM32G483xE: 512KB Flash, 128KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_512
    FLASH_SIZE = 0x80000
    RAM_SIZE = 0x20000
    SVD_NAME = "STM32G483.svd"


class STM32G484xE(_STM32G4Target):
    """STM32G484xE: 512KB Flash, 128KB SRAM."""
    FLASH_ALGO = FLASH_ALGO_512
    FLASH_SIZE = 0x80000
    RAM_SIZE = 0x20000
    SVD_NAME = "STM32G484.svd"


# 设备库 part_number（小写）到目标类的映射，由 builtin/__init__.py 合并进 BUILTIN_TARGETS。
ALIASES = {
    "stm32g431cbtx": STM32G431x8,
    "stm32g431cbtxz": STM32G431x8Z,
    "stm32g431cbux": STM32G431x8,
    "stm32g431cbyx": STM32G431x8,
    "stm32g431kbtx": STM32G431x8,
    "stm32g431kbux": STM32G431x8,
    "stm32g431mbtx": STM32G431x8,
    "stm32g431rbix": STM32G431x8,
    "stm32g431rbtx": STM32G431x8,
    "stm32g431rbtxz": STM32G431x8Z,
    "stm32g431vbtx": STM32G431x8,
    "stm32g441cbtx": STM32G441x8,
    "stm32g441cbux": STM32G441x8,
    "stm32g441cbyx": STM32G441x8,
    "stm32g441kbtx": STM32G441x8,
    "stm32g441kbux": STM32G441x8,
    "stm32g441mbtx": STM32G441x8,
    "stm32g441rbix": STM32G441x8,
    "stm32g441rbtx": STM32G441x8,
    "stm32g441vbtx": STM32G441x8,
    "stm32g473cbtx": STM32G473xB,
    "stm32g473cbux": STM32G473xB,
    "stm32g473cctx": STM32G473xC,
    "stm32g473ccux": STM32G473xC,
    "stm32g473cetx": STM32G473xE,
    "stm32g473ceux": STM32G473xE,
    "stm32g473mbtx": STM32G473xB,
    "stm32g473mctx": STM32G473xC,
    "stm32g473metx": STM32G473xE,
    "stm32g473meyx": STM32G473xE,
    "stm32g473pbix": STM32G473xB,
    "stm32g473pcix": STM32G473xC,
    "stm32g473peix": STM32G473xE,
    "stm32g473qbtx": STM32G473xB,
    "stm32g473qctx": STM32G473xC,
    "stm32g473qetx": STM32G473xE,
    "stm32g473rbtx": STM32G473xB,
    "stm32g473rctx": STM32G473xC,
    "stm32g473retx": STM32G473xE,
    "stm32g473vbhx": STM32G473xB,
    "stm32g473vbtx": STM32G473xB,
    "stm32g473vchx": STM32G473xC,
    "stm32g473vctx": STM32G473xC,
    "stm32g473vehx": STM32G473xE,
    "stm32g473vetx": STM32G473xE,
    "stm32g474cbtx": STM32G474xB,
    "stm32g474cbux": STM32G474xB,
    "stm32g474cctx": STM32G474xC,
    "stm32g474ccux": STM32G474xC,
    "stm32g474cetx": STM32G474xE,
    "stm32g474ceux": STM32G474xE,
    "stm32g474mbtx": STM32G474xB,
    "stm32g474mctx": STM32G474xC,
    "stm32g474metx": STM32G474xE,
    "stm32g474meyx": STM32G474xE,
    "stm32g474pbix": STM32G474xB,
    "stm32g474pcix": STM32G474xC,
    "stm32g474peix": STM32G474xE,
    "stm32g474qbtx": STM32G474xB,
    "stm32g474qctx": STM32G474xC,
    "stm32g474qetx": STM32G474xE,
    "stm32g474rbtx": STM32G474xB,
    "stm32g474rctx": STM32G474xC,
    "stm32g474retx": STM32G474xE,
    "stm32g474vbhx": STM32G474xB,
    "stm32g474vbtx": STM32G474xB,
    "stm32g474vchx": STM32G474xC,
    "stm32g474vctx": STM32G474xC,
    "stm32g474vehx": STM32G474xE,
    "stm32g474vetx": STM32G474xE,
    "stm32g483cetx": STM32G483xE,
    "stm32g483ceux": STM32G483xE,
    "stm32g483metx": STM32G483xE,
    "stm32g483meyx": STM32G483xE,
    "stm32g483peix": STM32G483xE,
    "stm32g483qetx": STM32G483xE,
    "stm32g483retx": STM32G483xE,
    "stm32g483vehx": STM32G483xE,
    "stm32g483vetx": STM32G483xE,
    "stm32g484cetx": STM32G484xE,
    "stm32g484ceux": STM32G484xE,
    "stm32g484metx": STM32G484xE,
    "stm32g484meyx": STM32G484xE,
    "stm32g484peix": STM32G484xE,
    "stm32g484qetx": STM32G484xE,
    "stm32g484retx": STM32G484xE,
    "stm32g484vehx": STM32G484xE,
    "stm32g484vetx": STM32G484xE,
}
