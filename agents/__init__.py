# SIPP Office Manager — agents package
from .file_renamer import FileRenamerAgent
from .ar_checker import ARCheckerAgent
from .bank_downloader import BankDownloaderAgent
from .cash_management import CashManagementAgent
from .ppa_invoicing import PPAInvoicingAgent
from .om_manager import OMManagerAgent
from .om_weekly import OMWeeklyAgent
from .om_threads import OMThreadsAgent
from .om_case_agent import OMCaseAgent
from .ap_checker import APCheckerAgent
from .infra_check import InfraCheckAgent
from .entity_calendar import EntityCalendarAgent

# v2 agents (dev2)
from .storage_monitor import StorageMonitorAgent
from .bess_sizing import BessSizingAgent
from .debt_register import DebtRegisterAgent
from .tax_equity import TaxEquityAgent
from .sale_leaseback import SaleLeasebackAgent
from .dscr_monitor import DscrMonitorAgent
from .reserve_manager import ReserveManagerAgent
from .lender_packager import LenderPackagerAgent
from .pm_scheduler import PmSchedulerAgent
from .contract_ledger import ContractLedgerAgent
from .rec_tracker import RecTrackerAgent
from .curtailment_tracker import CurtailmentTrackerAgent
from .meter_trueup import MeterTrueupAgent
from .market_feed import MarketFeedAgent

AGENT_CLASSES = {
    "file_renamer":    FileRenamerAgent,
    "ar_checker":      ARCheckerAgent,
    "bank_downloader": BankDownloaderAgent,
    "cash_management": CashManagementAgent,
    "ppa_invoicing":   PPAInvoicingAgent,
    "om_manager":      OMManagerAgent,
    "om_weekly":       OMWeeklyAgent,
    "om_threads":      OMThreadsAgent,
    "om_case_agent":   OMCaseAgent,
    "ap_checker":      APCheckerAgent,
    "infra_check":     InfraCheckAgent,
    "entity_calendar": EntityCalendarAgent,
    # v2 agents (dev2)
    "storage_monitor":  StorageMonitorAgent,
    "bess_sizing":      BessSizingAgent,
    "debt_register":    DebtRegisterAgent,
    "tax_equity":       TaxEquityAgent,
    "sale_leaseback":   SaleLeasebackAgent,
    "dscr_monitor":     DscrMonitorAgent,
    "reserve_manager":  ReserveManagerAgent,
    "lender_packager":  LenderPackagerAgent,
    "pm_scheduler":     PmSchedulerAgent,
    "contract_ledger":  ContractLedgerAgent,
    "rec_tracker":      RecTrackerAgent,
    "curtailment_tracker": CurtailmentTrackerAgent,
    "meter_trueup":        MeterTrueupAgent,
    "market_feed":         MarketFeedAgent,
}