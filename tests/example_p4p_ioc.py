import asyncio
import enum
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from fastcs.attributes import AttributeIO, AttributeIORef, AttrR, AttrRW, AttrW
from fastcs.controllers import Controller, ControllerSpec, ControllerVector
from fastcs.datatypes import Array1D, DType_T, Limits, NumericLimits, Table
from fastcs.launch import FastCS
from fastcs.methods import command, scan
from fastcs.transports.epics import EpicsGUIOptions
from fastcs.transports.epics.pva import EpicsPVATransport


@dataclass
class SimpleAttributeIORef(AttributeIORef):
    pass


class SimpleAttributeIO(AttributeIO[DType_T, SimpleAttributeIORef]):
    async def send(self, attr: AttrW[DType_T, SimpleAttributeIORef], value):
        if isinstance(attr, AttrRW):
            await attr.update(value)


class FEnum(enum.Enum):
    A = 0
    B = 1
    C = "VALUES ARE ARBITRARY"
    D = 2
    E = 5


class ParentController(Controller):
    description = "some controller"
    a: AttrRW = AttrRW(
        int,
        limits=NumericLimits(
            control=Limits(high=400_000),
            alarm=Limits(high=40_000),
            warning=Limits(high=4_000),
        ),
        io_ref=SimpleAttributeIORef(),
    )
    b: AttrW = AttrW(
        float,
        limits=NumericLimits(control=Limits(low=-1), alarm=Limits(low=-0.5)),
        io_ref=SimpleAttributeIORef(),
    )

    table: AttrRW = AttrRW(
        Table,
        structured_dtype=[("A", np.int32), ("B", "i"), ("C", "?"), ("D", np.float64)],
        io_ref=SimpleAttributeIORef(),
    )

    def __init__(self, description=None):
        simple_attribute_io = SimpleAttributeIO()
        super().__init__(description, ios=[simple_attribute_io])
        self.add_sub_controller(
            "child",
            ChildVector(
                {
                    1: ChildController(
                        description="some sub controller",
                        ios=[simple_attribute_io],
                    ),
                    2: ChildController(
                        description="another sub controller",
                        ios=[simple_attribute_io],
                    ),
                },
                description="some child vector",
            ),
        )


class ChildController(Controller):
    fail_on_next_e = True
    c: AttrW = AttrW(int, io_ref=SimpleAttributeIORef())

    def __init__(self, description=None, ios=None):
        super().__init__(description, ios)

    @command()
    async def d(self):
        print("D: RUNNING")
        await asyncio.sleep(0.1)
        print("D: FINISHED")
        await self.j.update(self.j.get() + 1)

    e: AttrR = AttrR(bool, io_ref=SimpleAttributeIORef())

    @scan(1)
    async def flip_flop(self):
        await self.e.update(not self.e.get())

    f: AttrRW = AttrRW(FEnum)
    g: AttrRW = AttrRW(Array1D[np.int64], shape=(3,))
    h: AttrRW = AttrRW(Array1D[np.float64], shape=(3, 3))

    @command()
    async def i(self):
        print("I: RUNNING")
        await asyncio.sleep(0.1)
        if self.fail_on_next_e:
            self.fail_on_next_e = False
            raise RuntimeError("I: FAILED WITH THIS WEIRD ERROR")
        else:
            self.fail_on_next_e = True
            print("I: FINISHED")
            await self.j.update(self.j.get() + 1)

    j: AttrR = AttrR(int)


class ChildVector(ControllerVector):
    vector_attribute: AttrR = AttrR(int)

    def __init__(self, children, description=None):
        super().__init__(children, description)


def run(id="P4P_TEST_DEVICE", gui_dir: Path = Path("opis")):
    p4p_options = EpicsPVATransport(
        gui=EpicsGUIOptions(output_dir=gui_dir, title="Demo P4P")
    )
    fastcs = FastCS([ControllerSpec(id, ParentController)], [p4p_options])
    fastcs.run()


if __name__ == "__main__":
    run()
