# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Corrections to instruction_table.py, which stays as it was made from LLVM."""

from typing import Final

# What the book says and LLVM does not, or says otherwise because a compiler needs no more: z/Architecture Principles of Operation, the definitions
# and the characteristics in Appendix B. instructions.py lays it over the table.
KEEP: Final = """bal balr bas basr bassm bras brasl brct brctg brxh brxhg brxle brxlg
crj cgrj cij cgij clrj clgrj clij clgij"""  # the condition code stays
SET: Final = "iac mvcos ptf tre vfce vfch vfche"  # they set the condition code
STORAGE: Final = "efpc: lfpc:l pfd: pfdrl: sfpc: tabort: ptff:s"  # what they do with storage
LENGTHS: Final = """\
1 | cli cliy mvi mviy ni niy oi oiy stnsm stosm tm tmy xi xiy
2 | cghrl chhsi chrl clghrl clhhsi clhrl lghrl lhrl llghrl llhrl mvhhi sthrl
4 | alsi asi cal calgf cgfrl chsi clfhsi clgfrl clrl crl cs csy laa laal lan lao lax lgfrl llgfrl lpd lrl mvhi stcrw strl
8 | agsi algsi calg cds cdsy cghsi cgrl clghsi clgrl csg cvby cvdy laag laalg lang laog laxg lgrl lpdg mvghi stgrl strag tpi
16 | cdsg cvbg cvdg vlbr vler vlrl vlrlr vpkz vstbr vster vstl vstrl vstrlr vupkz
24 | lgsc stgsc
52 | msch stsch
96 | tsch
256 | tbegin tbeginc
4096 | stsi"""  # bytes of the storage operand
