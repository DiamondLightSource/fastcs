from fastcs.util import optional_dependency

# EPICS option classes are pure-Python and have no runtime EPICS dependency, so
# they're always importable. Keep them in their own block so a missing CA or
# PVA runtime doesn't hide them from config-schema consumers.
from .epics.options import EpicsCAOptions as EpicsCAOptions
from .epics.options import EpicsDocsOptions as EpicsDocsOptions
from .epics.options import EpicsGUIOptions as EpicsGUIOptions
from .epics.options import EpicsPVAOptions as EpicsPVAOptions
from .transport import Transport as Transport

with optional_dependency("softioc", "pvi"):
    from .epics.ca.transport import EpicsCATransport as EpicsCATransport

with optional_dependency("p4p", "pvi"):
    from .epics.pva.transport import EpicsPVATransport as EpicsPVATransport

with optional_dependency("strawberry", "uvicorn"):
    from .graphql.transport import GraphQLTransport as GraphQLTransport

with optional_dependency("fastapi", "numpy", "uvicorn"):
    from .rest.transport import RestTransport as RestTransport

with optional_dependency("tango"):
    from .tango.options import TangoDSROptions as TangoDSROptions
    from .tango.transport import TangoTransport as TangoTransport
