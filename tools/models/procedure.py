from typing import Optional, List, Dict, Any
from datetime import datetime
from pydantic import BaseModel


class ProcedureDefinitionModel(BaseModel):
    procedure_name: str
    ROUTINE_SCHEMA: str
    ROUTINE_DEFINITION: str
    status: Optional[bool] = False

class ProcedureModel(BaseModel):
    procedure_name: str
    ROUTINE_SCHEMA: str
    ROUTINE_TYPE: str

class ConversionAnalysis(BaseModel):
    """Analysis results from T-SQL procedure examination"""
    variables: List[str] = []
    output_parameters: List[str] = []
    has_try_catch: bool = False
    has_cursors: bool = False
    has_temp_tables: bool = False
    has_table_variables: bool = False
    complexity_score: float = 0.0
    potential_issues: List[str] = []

class ConversionResult(BaseModel):
    """Complete conversion result with metadata"""
    original_procedure: ProcedureDefinitionModel
    converted_code: str
    analysis: Dict[str, Any]
    conversion_success: bool = False
    warnings: List[str] = []
    conversion_timestamp: datetime = datetime.now()
    source_dialect: str = "SQL Server"
    target_dialect: str = "PostgreSQL"
    
    class Config:
        arbitrary_types_allowed = True

class MigrationBatch(BaseModel):
    """Represents a batch of procedure migrations"""
    batch_id: str
    procedures: List[ConversionResult]
    batch_timestamp: datetime = datetime.now()
    success_count: int = 0
    failure_count: int = 0
    total_procedures: int = 0
    
    def __init__(self, **data):
        super().__init__(**data)
        self.total_procedures = len(self.procedures)
        self.success_count = sum(1 for p in self.procedures if p.conversion_success)
        self.failure_count = self.total_procedures - self.success_count
    
    @property
    def success_rate(self) -> float:
        if self.total_procedures == 0:
            return 0.0
        return (self.success_count / self.total_procedures) * 100
    
    @property
    def summary(self) -> Dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "total_procedures": self.total_procedures,
            "successful_conversions": self.success_count,
            "failed_conversions": self.failure_count,
            "success_rate": f"{self.success_rate:.1f}%",
            "timestamp": self.batch_timestamp.isoformat()
        }
