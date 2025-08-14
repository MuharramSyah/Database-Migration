from typing import Optional, List, Dict, Any
from datetime import datetime
from pydantic import BaseModel


class ColumnDefinitionModel(BaseModel):
    """Model for table column definition"""
    column_name: str
    data_type: str
    character_maximum_length: Optional[int] = None
    numeric_precision: Optional[int] = None
    numeric_scale: Optional[int] = None
    is_nullable: bool = True
    column_default: Optional[str] = None
    ordinal_position: int
    is_identity: bool = False
    is_primary_key: bool = False
    is_foreign_key: bool = False
    foreign_key_table: Optional[str] = None
    foreign_key_column: Optional[str] = None


class IndexDefinitionModel(BaseModel):
    """Model for table index definition"""
    index_name: str
    index_type: str  # 'PRIMARY KEY', 'UNIQUE', 'INDEX', 'CLUSTERED', etc.
    columns: List[str]
    is_unique: bool = False
    is_clustered: bool = False
    include_columns: List[str] = []


class ConstraintDefinitionModel(BaseModel):
    """Model for table constraint definition"""
    constraint_name: str
    constraint_type: str  # 'PRIMARY KEY', 'FOREIGN KEY', 'UNIQUE', 'CHECK'
    columns: List[str]
    referenced_table: Optional[str] = None
    referenced_columns: List[str] = []
    check_condition: Optional[str] = None


class TableDefinitionModel(BaseModel):
    """Model for complete table definition"""
    table_name: str
    schema_name: str
    columns: List[ColumnDefinitionModel]
    indexes: List[IndexDefinitionModel] = []
    constraints: List[ConstraintDefinitionModel] = []
    table_comment: Optional[str] = None
    estimated_row_count: Optional[int] = None


class TableConversionResult(BaseModel):
    """Result of table conversion process"""
    original_table: TableDefinitionModel
    converted_ddl: str
    conversion_success: bool = False
    warnings: List[str] = []
    conversion_timestamp: datetime = datetime.now()
    source_dialect: str = "SQL Server"
    target_dialect: str = "PostgreSQL"
    data_type_mappings: Dict[str, str] = {}
    
    class Config:
        arbitrary_types_allowed = True


class TableMigrationBatch(BaseModel):
    """Represents a batch of table migrations"""
    batch_id: str
    tables: List[TableConversionResult]
    batch_timestamp: datetime = datetime.now()
    success_count: int = 0
    failure_count: int = 0
    total_tables: int = 0
    
    def __init__(self, **data):
        super().__init__(**data)
        self.total_tables = len(self.tables)
        self.success_count = sum(1 for t in self.tables if t.conversion_success)
        self.failure_count = self.total_tables - self.success_count
    
    @property
    def success_rate(self) -> float:
        if self.total_tables == 0:
            return 0.0
        return (self.success_count / self.total_tables) * 100
    
    @property
    def summary(self) -> Dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "total_tables": self.total_tables,
            "successful_conversions": self.success_count,
            "failed_conversions": self.failure_count,
            "success_rate": f"{self.success_rate:.1f}%",
            "timestamp": self.batch_timestamp.isoformat()
        }


class TableConversionAnalysis(BaseModel):
    """Analysis results from SQL Server table examination"""
    has_identity_columns: bool = False
    has_computed_columns: bool = False
    has_xml_columns: bool = False
    has_hierarchyid_columns: bool = False
    has_geography_columns: bool = False
    has_geometry_columns: bool = False
    has_filestream_columns: bool = False
    has_sparse_columns: bool = False
    has_clustered_indexes: bool = False
    has_filtered_indexes: bool = False
    has_columnstore_indexes: bool = False
    has_check_constraints: bool = False
    has_foreign_keys: bool = False
    complexity_score: float = 0.0
    potential_issues: List[str] = []
    recommended_actions: List[str] = []