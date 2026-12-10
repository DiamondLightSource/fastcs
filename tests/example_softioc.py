import asyncio
from enum import IntEnum
from pathlib import Path

from fastcs.attributes import AttrR, AttrRW, AttrW
from fastcs.control_system import FastCS
from fastcs.controllers import Controller, ControllerSpec, ControllerVector
from fastcs.datatypes import Limits, NumericLimits
from fastcs.methods import command
from fastcs.transports.epics.ca.transport import (
    EpicsCAOptions,
    EpicsCATransport,
    EpicsGUIOptions,
)
from fastcs.transports.epics.options import CommandAlias, EnumMapping


class ExampleEnum(IntEnum):
    Invalid = 0
    Idle = 1
    Active = 2


class ParentController(Controller):
    a: AttrR = AttrR(int, initial_value=10)
    b: AttrRW = AttrRW(int)

    def __init__(self):
        super().__init__()
        self.add_sub_controller(
            "ChildVector", ControllerVector({i: ChildController() for i in range(2)})
        )


class ChildController(Controller):
    fail_on_next_e: bool = True
    c: AttrW = AttrW(
        int,
        limits=NumericLimits(
            control=Limits(high=400_000),
            alarm=Limits(high=40_000),
            warning=Limits(high=4_000),
        ),
    )
    d_calls: AttrR = AttrR(int)

    @command()
    async def d(self):
        print("D: RUNNING")
        await self.d_calls.update(self.d_calls.get() + 1)
        await asyncio.sleep(0)
        if self.fail_on_next_e:
            self.fail_on_next_e = False
            raise RuntimeError("D: FAILED WITH THIS WEIRD ERROR")
        else:
            self.fail_on_next_e = True
            print("D: FINISHED")

    e: AttrRW = AttrRW(ExampleEnum, initial_value=ExampleEnum.Active)


def run(id="SOFTIOC_TEST_DEVICE", gui_dir: Path = Path("opis")):
    gui_options = EpicsGUIOptions(output_dir=gui_dir, title="Demo Vector")
    fastcs = FastCS(
        [ControllerSpec(id, ParentController)],
        [
            EpicsCATransport(
                epicsca=EpicsCAOptions(
                    aliases={
                        f"{id}:A": [f"{id}:AliasA1", f"{id}:AliasA2"],
                        f"{id}:B": f"{id}:AliasB",
                        f"{id}:B_RBV": f"{id}:AliasB_RBV",
                        f"{id}:ChildVector:0:E": EnumMapping(
                            pv=f"{id}:EnumAliasE", mapping={"Off": 1, "On": 2}
                        ),
                        f"{id}:ChildVector:0:E_RBV": EnumMapping(
                            pv=f"{id}:EnumAliasE_RBV", mapping={"Off": 1, "On": 2}
                        ),
                        f"{id}:ChildVector:0:D": CommandAlias(
                            pv=f"{id}:EnumAliasD",
                            triggers={"Idle": False, "Active": True},
                        ),
                        # Shares EnumAliasD, triggered by the opposite label
                        f"{id}:ChildVector:1:D": CommandAlias(
                            pv=f"{id}:EnumAliasD",
                            triggers={"Idle": True, "Active": False},
                        ),
                    }
                ),
                gui=gui_options,
            )
        ],
    )
    fastcs.run(interactive=False)


if __name__ == "__main__":
    run()
