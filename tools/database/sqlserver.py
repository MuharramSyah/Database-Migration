import os

import structlog
import uuid
import re

from typing import List, Optional, Dict
from sqlalchemy import text
from tools.database.base import SQL
from tools.models.procedure import ProcedureDefinitionModel, ConversionResult, MigrationBatch
from tools.models.table import (
    TableDefinitionModel, ColumnDefinitionModel, IndexDefinitionModel, 
    ConstraintDefinitionModel, TableConversionResult, TableMigrationBatch,
    TableConversionAnalysis
)
from tools.llm.conversion import SQLConverter

logger = structlog.get_logger(__name__)

class SQLServer(SQL):
    def __init__(self, dsn: str):
        super().__init__()
        self.engine = dsn

    def list_schema(self) -> List[str]:
        """
        Get All schema in SQL Server
        :return: List of all schema in SQL Server
        """
        query = "SELECT name AS schema_name FROM sys.schemas ORDER BY name"
        with self.engine.connect() as conn:
            result = conn.execute(text(query)).mappings().all()
            return [row['schema_name'] for row in result]

    def list_procedure(self, schema: Optional[str]=None) -> List[ProcedureDefinitionModel]:
        """
        Get all procedure definition in SQL Server
        :param schema: Optional - Specific schema in SQL Server
        :return: List of all procedure definition in SQL Server
        """
        raw_query = """
                    SELECT SPECIFIC_NAME AS procedure_name,
                           ROUTINE_SCHEMA,
                           ROUTINE_TYPE,
                           ROUTINE_DEFINITION
                    FROM INFORMATION_SCHEMA.ROUTINES
                    WHERE ROUTINE_TYPE = 'PROCEDURE' \
                    """
        if schema:
            raw_query = f"{raw_query} AND ROUTINE_SCHEMA = :schema"

        query = raw_query

        with self.engine.connect() as conn:
            if schema:
                result = conn.execute(text(query), {"schema": schema}).mappings().all()
            else:
                result = conn.execute(text(query)).mappings().all()
            logger.info("Total Rows", total=len(result))
            return [ProcedureDefinitionModel(**row) for row in result]

    def create_schema(self, schema: str):
        """
        Create schema in SQL Server
        :param schema:
        :return:
        """
        if not schema.isidentifier():
            raise ValueError("Invalid schema name")

        query = f'CREATE SCHEMA IF NOT EXISTS "{schema}";'
        with self.engine.connect() as conn:
            try:
                conn.execute(query)
                conn.commit()
            except Exception as e:
                logger.error("Failed to create schema", error=str(e))
                raise

    async def convert_procedures_to_postgresql(self, procedures: List[ProcedureDefinitionModel] | ProcedureDefinitionModel, 
                                             batch_id: Optional[str] = None, batch_size: int = 10) -> MigrationBatch:
        """
        Convert SQL Server procedures to PostgreSQL with enhanced tracking and batching
        :param procedures: Single procedure or list of procedures to convert
        :param batch_id: Optional batch identifier
        :param batch_size: Maximum number of procedures to process in each batch (default: 10)
        :return: MigrationBatch with conversion results
        """
        if batch_id is None:
            batch_id = str(uuid.uuid4())

        # Handle single procedure case
        if isinstance(procedures, ProcedureDefinitionModel):
            logger.info("Starting SQL Server to PostgreSQL conversion", 
                       batch_id=batch_id, 
                       procedure_count=1)

            try:
                conversion_results = await self.convert_sqlserver_to_postgresql(procedures)
                
                # Ensure we have a list for batch processing
                if isinstance(conversion_results, ConversionResult):
                    conversion_results = [conversion_results]
                
                # Create migration batch
                migration_batch = MigrationBatch(
                    batch_id=batch_id,
                    procedures=conversion_results
                )
                
                logger.info("Conversion batch completed", 
                           batch_id=batch_id,
                           success_rate=f"{migration_batch.success_rate:.1f}%",
                           successful=migration_batch.success_count,
                           failed=migration_batch.failure_count)
                
                return migration_batch
                
            except Exception as e:
                logger.error("Batch conversion failed", batch_id=batch_id, error=str(e))
                # Create a failed batch
                empty_results = [ConversionResult(
                    original_procedure=procedures,
                    converted_code=f"-- ERROR: Batch conversion failed: {str(e)}",
                    analysis={},
                    conversion_success=False,
                    warnings=[f"Batch conversion error: {str(e)}"]
                )]
                
                return MigrationBatch(
                    batch_id=batch_id,
                    procedures=empty_results
                )

        # Handle multiple procedures with batching
        total_procedures = len(procedures)
        logger.info("Starting SQL Server to PostgreSQL conversion with batching", 
                   batch_id=batch_id, 
                   total_procedures=total_procedures,
                   batch_size=batch_size,
                   total_batches=(total_procedures + batch_size - 1) // batch_size)

        all_conversion_results = []
        
        try:
            # Process procedures in batches
            for i in range(0, total_procedures, batch_size):
                batch_procedures = procedures[i:i + batch_size]
                batch_number = (i // batch_size) + 1
                total_batches = (total_procedures + batch_size - 1) // batch_size
                
                logger.info("Processing batch", 
                           batch_id=batch_id,
                           batch_number=batch_number,
                           total_batches=total_batches,
                           procedures_in_batch=len(batch_procedures))
                
                try:
                    batch_conversion_results = await self.convert_sqlserver_to_postgresql(batch_procedures)
                    
                    # Ensure we have a list
                    if isinstance(batch_conversion_results, ConversionResult):
                        batch_conversion_results = [batch_conversion_results]
                    
                    all_conversion_results.extend(batch_conversion_results)
                    
                    logger.info("Batch processed successfully", 
                               batch_id=batch_id,
                               batch_number=batch_number,
                               successful_in_batch=sum(1 for r in batch_conversion_results if r.conversion_success),
                               failed_in_batch=sum(1 for r in batch_conversion_results if not r.conversion_success))
                    
                except Exception as batch_error:
                    logger.error("Batch processing failed", 
                               batch_id=batch_id,
                               batch_number=batch_number,
                               error=str(batch_error))
                    
                    # Create failed results for this batch
                    failed_results = [ConversionResult(
                        original_procedure=proc,
                        converted_code=f"-- ERROR: Batch {batch_number} conversion failed: {str(batch_error)}",
                        analysis={},
                        conversion_success=False,
                        warnings=[f"Batch {batch_number} conversion error: {str(batch_error)}"]
                    ) for proc in batch_procedures]
                    
                    all_conversion_results.extend(failed_results)
            
            # Create final migration batch
            migration_batch = MigrationBatch(
                batch_id=batch_id,
                procedures=all_conversion_results
            )
            
            logger.info("All batches conversion completed", 
                       batch_id=batch_id,
                       total_procedures=total_procedures,
                       success_rate=f"{migration_batch.success_rate:.1f}%",
                       successful=migration_batch.success_count,
                       failed=migration_batch.failure_count)
            
            return migration_batch
            
        except Exception as e:
            logger.error("Overall batch conversion failed", batch_id=batch_id, error=str(e))
            # Create a failed batch for all procedures
            empty_results = [ConversionResult(
                original_procedure=proc,
                converted_code=f"-- ERROR: Overall batch conversion failed: {str(e)}",
                analysis={},
                conversion_success=False,
                warnings=[f"Overall batch conversion error: {str(e)}"]
            ) for proc in procedures]
            
            return MigrationBatch(
                batch_id=batch_id,
                procedures=empty_results
            )

    def get_procedure_dependencies(self, procedure_name: str, schema: Optional[str] = None) -> List[Dict]:
        """
        Get dependencies for a specific procedure (tables, other procedures, etc.)
        :param procedure_name: Name of the procedure
        :param schema: Optional schema name
        :return: List of dependencies
        """
        # Query to find procedure dependencies
        dependency_query = """
        SELECT DISTINCT 
            referenced_schema_name,
            referenced_entity_name,
            referenced_class_desc
        FROM sys.sql_expression_dependencies sed
        INNER JOIN sys.objects o ON sed.referencing_id = o.object_id
        INNER JOIN sys.schemas s ON o.schema_id = s.schema_id
        WHERE o.type = 'P'
          AND o.name = :procedure_name
        """
        
        if schema:
            dependency_query += " AND s.name = :schema"
        
        with self.engine.connect() as conn:
            try:
                if schema:
                    result = conn.execute(text(dependency_query), 
                                        {"procedure_name": procedure_name, "schema": schema}).mappings().all()
                else:
                    result = conn.execute(text(dependency_query), 
                                        {"procedure_name": procedure_name}).mappings().all()
                
                return [dict(row) for row in result]
            except Exception as e:
                logger.error("Failed to get procedure dependencies", 
                           procedure_name=procedure_name, error=str(e))
                return []

    def analyze_conversion_complexity(self, procedures: List[ProcedureDefinitionModel]) -> Dict:
        """
        Analyze the overall complexity of a batch conversion
        :param procedures: List of procedures to analyze
        :return: Complexity analysis summary
        """
        total_complexity = 0
        feature_summary = {
            'variables': 0,
            'output_parameters': 0,
            'try_catch_blocks': 0,
            'cursors': 0,
            'temp_tables': 0,
            'table_variables': 0
        }
        
        high_complexity_procedures = []
        
        for proc in procedures:
            analysis = self.analyze_tsql_procedure(proc.ROUTINE_DEFINITION)
            complexity_score = analysis['complexity_score']
            total_complexity += complexity_score
            
            # Update feature summary
            feature_summary['variables'] += len(analysis['variables'])
            feature_summary['output_parameters'] += len(analysis['output_parameters'])
            if analysis['has_try_catch']:
                feature_summary['try_catch_blocks'] += 1
            if analysis['has_cursors']:
                feature_summary['cursors'] += 1
            if analysis['has_temp_tables']:
                feature_summary['temp_tables'] += 1
            if analysis['has_table_variables']:
                feature_summary['table_variables'] += 1
            
            # Mark high complexity procedures
            if complexity_score > 10:
                high_complexity_procedures.append({
                    'name': proc.procedure_name,
                    'schema': proc.ROUTINE_SCHEMA,
                    'complexity_score': complexity_score,
                    'issues': analysis['potential_issues']
                })
        
        avg_complexity = total_complexity / len(procedures) if procedures else 0
        
        return {
            'total_procedures': len(procedures),
            'average_complexity': avg_complexity,
            'total_complexity': total_complexity,
            'feature_summary': feature_summary,
            'high_complexity_procedures': high_complexity_procedures,
            'estimated_conversion_time': self._estimate_conversion_time(total_complexity)
        }
    
    def _estimate_conversion_time(self, complexity_score: float) -> str:
        """
        Estimate conversion time based on complexity score
        :param complexity_score: Total complexity score
        :return: Estimated time as string
        """
        # Simple estimation: 2 minutes per complexity point for manual review
        # Plus 30 seconds per procedure for automated conversion
        estimated_minutes = (complexity_score * 2) + (complexity_score * 0.5)
        
        if estimated_minutes < 60:
            return f"{int(estimated_minutes)} minutes"
        else:
            hours = int(estimated_minutes // 60)
            minutes = int(estimated_minutes % 60)
            return f"{hours}h {minutes}m"
    
    def analyze_tsql_procedure(self, procedure_definition: str) -> Dict:
        """
        Analyze T-SQL procedure definition for complexity and conversion issues
        :param procedure_definition: T-SQL procedure code
        :return: Analysis results
        """
        if not procedure_definition:
            return {
                'complexity_score': 0,
                'variables': [],
                'output_parameters': [],
                'has_try_catch': False,
                'has_cursors': False,
                'has_temp_tables': False,
                'has_table_variables': False,
                'potential_issues': []
            }
        
        analysis = {
            'complexity_score': 1,  # Base complexity
            'variables': [],
            'output_parameters': [],
            'has_try_catch': False,
            'has_cursors': False,
            'has_temp_tables': False,
            'has_table_variables': False,
            'potential_issues': []
        }
        
        # Analyze patterns
        for pattern_name, pattern in self.tsql_patterns.items():
            matches = re.findall(pattern, procedure_definition, re.IGNORECASE)
            
            if matches:
                if pattern_name == 'variables':
                    analysis['variables'].extend(matches)
                    analysis['complexity_score'] += len(matches) * 0.5
                    
                elif pattern_name == 'output_parameters':
                    analysis['output_parameters'].extend(matches)
                    analysis['complexity_score'] += len(matches) * 2
                    analysis['potential_issues'].append("Output parameters need conversion to PostgreSQL function returns")
                    
                elif pattern_name == 'try_catch':
                    analysis['has_try_catch'] = True
                    analysis['complexity_score'] += 3
                    analysis['potential_issues'].append("TRY/CATCH blocks need conversion to PostgreSQL EXCEPTION handling")
                    
                elif pattern_name == 'cursors':
                    analysis['has_cursors'] = True
                    analysis['complexity_score'] += 5
                    analysis['potential_issues'].append("Cursors need conversion to PostgreSQL FOR loops or refactoring")
                    
                elif pattern_name == 'temp_tables':
                    analysis['has_temp_tables'] = True
                    analysis['complexity_score'] += 2
                    analysis['potential_issues'].append("Temporary tables (#temp) need conversion to PostgreSQL temporary tables")
                    
                elif pattern_name == 'table_variables':
                    analysis['has_table_variables'] = True
                    analysis['complexity_score'] += 3
                    analysis['potential_issues'].append("Table variables need conversion to temporary tables or arrays")
                    
                elif pattern_name == 'dynamic_sql':
                    analysis['complexity_score'] += 4
                    analysis['potential_issues'].append("Dynamic SQL execution needs careful review for PostgreSQL compatibility")
                    
                elif pattern_name == 'sql_server_functions':
                    analysis['complexity_score'] += len(matches) * 0.5
                    analysis['potential_issues'].append("SQL Server specific functions need conversion to PostgreSQL equivalents")
        
        return analysis
    
    async def convert_sqlserver_to_postgresql(self, procedures: List[ProcedureDefinitionModel] | ProcedureDefinitionModel) -> List[ConversionResult] | ConversionResult:
        """
        Convert SQL Server procedures to PostgreSQL using enhanced conversion logic
        :param procedures: Single procedure or list of procedures
        :return: Conversion results
        """
        converter = SQLConverter()
        
        try:
            if isinstance(procedures, ProcedureDefinitionModel):
                # Single procedure conversion - the converter already returns ConversionResult
                converted_result = await converter.convert_sqlserver_to_postgresql(procedures)
                return converted_result
            else:
                # Batch conversion - the converter already handles batch processing
                converted_results = await converter.convert_sqlserver_to_postgresql(procedures)
                return converted_results
                
        except Exception as e:
            logger.error("Conversion process failed", error=str(e))
            raise

    def list_tables(self, schema: Optional[str] = None) -> List[str]:
        """
        Get all table names in SQL Server
        :param schema: Optional - Specific schema in SQL Server
        :return: List of table names
        """
        query = """
        SELECT TABLE_SCHEMA, TABLE_NAME
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_TYPE = 'BASE TABLE'
        """
        
        if schema:
            query += " AND TABLE_SCHEMA = :schema"
        
        query += " ORDER BY TABLE_SCHEMA, TABLE_NAME"
        
        with self.engine.connect() as conn:
            if schema:
                result = conn.execute(text(query), {"schema": schema}).mappings().all()
            else:
                result = conn.execute(text(query)).mappings().all()
            
            return [f"{row['TABLE_SCHEMA']}.{row['TABLE_NAME']}" for row in result]

    def get_table_definition(self, table_name: str, schema: str) -> TableDefinitionModel:
        """
        Get complete table definition including columns, indexes, and constraints
        :param table_name: Name of the table
        :param schema: Schema name
        :return: Complete table definition
        """
        # Get columns
        columns = self._get_table_columns(table_name, schema)
        
        # Get indexes
        indexes = self._get_table_indexes(table_name, schema)
        
        # Get constraints
        constraints = self._get_table_constraints(table_name, schema)
        
        # Get table comment and row count
        table_info = self._get_table_info(table_name, schema)
        
        return TableDefinitionModel(
            table_name=table_name,
            schema_name=schema,
            columns=columns,
            indexes=indexes,
            constraints=constraints,
            table_comment=table_info.get('table_comment'),
            estimated_row_count=table_info.get('row_count')
        )

    def _get_table_columns(self, table_name: str, schema: str) -> List[ColumnDefinitionModel]:
        """Get table column definitions from SQL Server"""
        query = """
        SELECT 
            c.COLUMN_NAME,
            c.DATA_TYPE,
            c.CHARACTER_MAXIMUM_LENGTH,
            c.NUMERIC_PRECISION,
            c.NUMERIC_SCALE,
            CASE WHEN c.IS_NULLABLE = 'YES' THEN 1 ELSE 0 END AS IS_NULLABLE,
            c.COLUMN_DEFAULT,
            c.ORDINAL_POSITION,
            CASE WHEN ic.COLUMN_NAME IS NOT NULL THEN 1 ELSE 0 END AS IS_IDENTITY,
            CASE WHEN pk.COLUMN_NAME IS NOT NULL THEN 1 ELSE 0 END AS IS_PRIMARY_KEY,
            CASE WHEN fk.COLUMN_NAME IS NOT NULL THEN 1 ELSE 0 END AS IS_FOREIGN_KEY,
            fk.REFERENCED_TABLE_NAME AS FOREIGN_KEY_TABLE,
            fk.REFERENCED_COLUMN_NAME AS FOREIGN_KEY_COLUMN
        FROM INFORMATION_SCHEMA.COLUMNS c
        LEFT JOIN (
            SELECT 
                TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE COLUMNPROPERTY(OBJECT_ID(TABLE_SCHEMA + '.' + TABLE_NAME), COLUMN_NAME, 'IsIdentity') = 1
        ) ic ON c.TABLE_SCHEMA = ic.TABLE_SCHEMA 
             AND c.TABLE_NAME = ic.TABLE_NAME 
             AND c.COLUMN_NAME = ic.COLUMN_NAME
        LEFT JOIN (
            SELECT 
                ku.TABLE_SCHEMA, ku.TABLE_NAME, ku.COLUMN_NAME
            FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE ku
            INNER JOIN INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc 
                ON ku.CONSTRAINT_NAME = tc.CONSTRAINT_NAME
                AND ku.TABLE_SCHEMA = tc.TABLE_SCHEMA
            WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
        ) pk ON c.TABLE_SCHEMA = pk.TABLE_SCHEMA 
             AND c.TABLE_NAME = pk.TABLE_NAME 
             AND c.COLUMN_NAME = pk.COLUMN_NAME
        LEFT JOIN (
            SELECT 
                ku.TABLE_SCHEMA, ku.TABLE_NAME, ku.COLUMN_NAME,
                rc.UNIQUE_CONSTRAINT_SCHEMA AS REFERENCED_TABLE_SCHEMA,
                rc.UNIQUE_CONSTRAINT_NAME,
                pk.TABLE_NAME AS REFERENCED_TABLE_NAME,
                pk.COLUMN_NAME AS REFERENCED_COLUMN_NAME
            FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE ku
            INNER JOIN INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS rc
                ON ku.CONSTRAINT_NAME = rc.CONSTRAINT_NAME
                AND ku.TABLE_SCHEMA = rc.CONSTRAINT_SCHEMA
            INNER JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE pk
                ON rc.UNIQUE_CONSTRAINT_NAME = pk.CONSTRAINT_NAME
                AND rc.UNIQUE_CONSTRAINT_SCHEMA = pk.TABLE_SCHEMA
        ) fk ON c.TABLE_SCHEMA = fk.TABLE_SCHEMA 
             AND c.TABLE_NAME = fk.TABLE_NAME 
             AND c.COLUMN_NAME = fk.COLUMN_NAME
        WHERE c.TABLE_NAME = :table_name AND c.TABLE_SCHEMA = :schema
        ORDER BY c.ORDINAL_POSITION
        """
        
        with self.engine.connect() as conn:
            result = conn.execute(text(query), {
                "table_name": table_name, 
                "schema": schema
            }).mappings().all()
            
            return [ColumnDefinitionModel(
                column_name=row['COLUMN_NAME'],
                data_type=row['DATA_TYPE'],
                character_maximum_length=row['CHARACTER_MAXIMUM_LENGTH'],
                numeric_precision=row['NUMERIC_PRECISION'],
                numeric_scale=row['NUMERIC_SCALE'],
                is_nullable=bool(row['IS_NULLABLE']),
                column_default=row['COLUMN_DEFAULT'],
                ordinal_position=row['ORDINAL_POSITION'],
                is_identity=bool(row['IS_IDENTITY']),
                is_primary_key=bool(row['IS_PRIMARY_KEY']),
                is_foreign_key=bool(row['IS_FOREIGN_KEY']),
                foreign_key_table=row['FOREIGN_KEY_TABLE'],
                foreign_key_column=row['FOREIGN_KEY_COLUMN']
            ) for row in result]

    def _get_table_indexes(self, table_name: str, schema: str) -> List[IndexDefinitionModel]:
        """Get table index definitions from SQL Server"""
        query = """
        SELECT 
            i.name AS INDEX_NAME,
            i.type_desc AS INDEX_TYPE,
            i.is_unique AS IS_UNIQUE,
            i.is_primary_key AS IS_PRIMARY_KEY,
            STRING_AGG(c.name, ', ') WITHIN GROUP (ORDER BY ic.key_ordinal) AS COLUMNS,
            STRING_AGG(CASE WHEN ic.is_included_column = 1 THEN c.name END, ', ') AS INCLUDE_COLUMNS
        FROM sys.indexes i
        INNER JOIN sys.objects o ON i.object_id = o.object_id
        INNER JOIN sys.schemas s ON o.schema_id = s.schema_id
        INNER JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
        INNER JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
        WHERE o.name = :table_name AND s.name = :schema AND i.is_hypothetical = 0
        GROUP BY i.name, i.type_desc, i.is_unique, i.is_primary_key
        ORDER BY i.name
        """
        
        with self.engine.connect() as conn:
            result = conn.execute(text(query), {
                "table_name": table_name, 
                "schema": schema
            }).mappings().all()
            
            return [IndexDefinitionModel(
                index_name=row['INDEX_NAME'],
                index_type=row['INDEX_TYPE'],
                columns=row['COLUMNS'].split(', ') if row['COLUMNS'] else [],
                is_unique=bool(row['IS_UNIQUE']),
                is_clustered='CLUSTERED' in row['INDEX_TYPE'],
                include_columns=row['INCLUDE_COLUMNS'].split(', ') if row['INCLUDE_COLUMNS'] else []
            ) for row in result]

    def _get_table_constraints(self, table_name: str, schema: str) -> List[ConstraintDefinitionModel]:
        """Get table constraint definitions from SQL Server"""
        query = """
        SELECT 
            tc.CONSTRAINT_NAME,
            tc.CONSTRAINT_TYPE,
            STRING_AGG(ku.COLUMN_NAME, ', ') AS COLUMNS,
            rc.UNIQUE_CONSTRAINT_SCHEMA AS REFERENCED_SCHEMA,
            pk_table.TABLE_NAME AS REFERENCED_TABLE,
            STRING_AGG(pk_ku.COLUMN_NAME, ', ') AS REFERENCED_COLUMNS,
            cc.CHECK_CLAUSE
        FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
        LEFT JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE ku 
            ON tc.CONSTRAINT_NAME = ku.CONSTRAINT_NAME 
            AND tc.TABLE_SCHEMA = ku.TABLE_SCHEMA
        LEFT JOIN INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS rc 
            ON tc.CONSTRAINT_NAME = rc.CONSTRAINT_NAME 
            AND tc.TABLE_SCHEMA = rc.CONSTRAINT_SCHEMA
        LEFT JOIN INFORMATION_SCHEMA.TABLE_CONSTRAINTS pk_table 
            ON rc.UNIQUE_CONSTRAINT_NAME = pk_table.CONSTRAINT_NAME 
            AND rc.UNIQUE_CONSTRAINT_SCHEMA = pk_table.TABLE_SCHEMA
        LEFT JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE pk_ku 
            ON rc.UNIQUE_CONSTRAINT_NAME = pk_ku.CONSTRAINT_NAME 
            AND rc.UNIQUE_CONSTRAINT_SCHEMA = pk_ku.TABLE_SCHEMA
        LEFT JOIN INFORMATION_SCHEMA.CHECK_CONSTRAINTS cc 
            ON tc.CONSTRAINT_NAME = cc.CONSTRAINT_NAME 
            AND tc.TABLE_SCHEMA = cc.CONSTRAINT_SCHEMA
        WHERE tc.TABLE_NAME = :table_name AND tc.TABLE_SCHEMA = :schema
        GROUP BY tc.CONSTRAINT_NAME, tc.CONSTRAINT_TYPE, rc.UNIQUE_CONSTRAINT_SCHEMA, 
                pk_table.TABLE_NAME, cc.CHECK_CLAUSE
        ORDER BY tc.CONSTRAINT_NAME
        """
        
        with self.engine.connect() as conn:
            result = conn.execute(text(query), {
                "table_name": table_name, 
                "schema": schema
            }).mappings().all()
            
            return [ConstraintDefinitionModel(
                constraint_name=row['CONSTRAINT_NAME'],
                constraint_type=row['CONSTRAINT_TYPE'],
                columns=row['COLUMNS'].split(', ') if row['COLUMNS'] else [],
                referenced_table=row['REFERENCED_TABLE'],
                referenced_columns=row['REFERENCED_COLUMNS'].split(', ') if row['REFERENCED_COLUMNS'] else [],
                check_condition=row['CHECK_CLAUSE']
            ) for row in result]

    def _get_table_info(self, table_name: str, schema: str) -> Dict:
        """Get additional table information like comments and row count"""
        query = """
        SELECT 
            t.name as table_name,
            ep.value as table_comment,
            p.rows as estimated_rows
        FROM sys.tables t
        INNER JOIN sys.schemas s ON t.schema_id = s.schema_id
        LEFT JOIN sys.extended_properties ep ON t.object_id = ep.major_id 
            AND ep.minor_id = 0 AND ep.name = 'MS_Description'
        LEFT JOIN sys.partitions p ON t.object_id = p.object_id AND p.index_id IN (0, 1)
        WHERE t.name = :table_name AND s.name = :schema
        """
        
        with self.engine.connect() as conn:
            result = conn.execute(text(query), {
                "table_name": table_name, 
                "schema": schema
            }).mappings().first()
            
            return {
                'table_comment': result['table_comment'] if result else None,
                'row_count': result['estimated_rows'] if result else 0
            }

    def analyze_table_complexity(self, table_def: TableDefinitionModel) -> TableConversionAnalysis:
        """
        Analyze SQL Server table for conversion complexity
        :param table_def: Table definition to analyze
        :return: Analysis results
        """
        analysis = TableConversionAnalysis()
        
        # Analyze columns for complexity
        for column in table_def.columns:
            if column.is_identity:
                analysis.has_identity_columns = True
                analysis.complexity_score += 2
                analysis.potential_issues.append(f"Identity column {column.column_name} needs conversion to PostgreSQL SERIAL or GENERATED")
            
            # Check for SQL Server specific data types
            sql_server_types = [
                'uniqueidentifier', 'money', 'smallmoney', 'datetime', 'datetime2',
                'datetimeoffset', 'smalldatetime', 'time', 'hierarchyid', 'geometry',
                'geography', 'xml', 'sql_variant', 'rowversion', 'timestamp'
            ]
            
            if column.data_type.lower() in sql_server_types:
                analysis.complexity_score += 1
                analysis.potential_issues.append(f"Data type {column.data_type} needs conversion")
            
            if column.data_type.lower() in ['xml']:
                analysis.has_xml_columns = True
            elif column.data_type.lower() in ['hierarchyid']:
                analysis.has_hierarchyid_columns = True
            elif column.data_type.lower() in ['geometry']:
                analysis.has_geometry_columns = True
            elif column.data_type.lower() in ['geography']:
                analysis.has_geography_columns = True
        
        # Analyze indexes
        for index in table_def.indexes:
            if index.is_clustered:
                analysis.has_clustered_indexes = True
                analysis.complexity_score += 1
                analysis.potential_issues.append(f"Clustered index {index.index_name} needs review - PostgreSQL doesn't have clustered indexes")
            
            if index.include_columns:
                analysis.complexity_score += 1
                analysis.potential_issues.append(f"Index {index.index_name} has included columns - needs conversion")
        
        # Analyze constraints
        for constraint in table_def.constraints:
            if constraint.constraint_type == 'CHECK':
                analysis.has_check_constraints = True
                analysis.complexity_score += 0.5
            elif constraint.constraint_type == 'FOREIGN KEY':
                analysis.has_foreign_keys = True
                analysis.complexity_score += 1
        
        # Add recommendations
        if analysis.has_identity_columns:
            analysis.recommended_actions.append("Convert IDENTITY columns to SERIAL or use GENERATED ALWAYS AS IDENTITY")
        
        if analysis.has_clustered_indexes:
            analysis.recommended_actions.append("Review clustered indexes and convert to appropriate PostgreSQL indexes")
        
        if analysis.complexity_score > 5:
            analysis.recommended_actions.append("Consider manual review due to high complexity")
        
        return analysis

    async def convert_tables_to_postgresql(self, tables: List[TableDefinitionModel] | TableDefinitionModel,
                                         batch_id: Optional[str] = None) -> TableMigrationBatch:
        """
        Convert SQL Server tables to PostgreSQL with enhanced tracking
        :param tables: Single table or list of tables to convert
        :param batch_id: Optional batch identifier
        :return: TableMigrationBatch with conversion results
        """
        
        if batch_id is None:
            batch_id = str(uuid.uuid4())
        
        logger.info("Starting SQL Server table to PostgreSQL conversion",
                   batch_id=batch_id,
                   table_count=1 if isinstance(tables, TableDefinitionModel) else len(tables))
        
        try:
            converter = SQLConverter()
            
            if isinstance(tables, TableDefinitionModel):
                # Single table conversion
                conversion_result = converter.convert_table_to_postgresql(tables)
                conversion_results = [conversion_result]
            else:
                # Batch conversion
                batch = converter.convert_tables_batch(tables)
                conversion_results = batch.tables
            
            # Create migration batch
            migration_batch = TableMigrationBatch(
                batch_id=batch_id,
                tables=conversion_results
            )
            
            logger.info("Table conversion batch completed",
                       batch_id=batch_id,
                       success_rate=f"{migration_batch.success_rate:.1f}%",
                       successful=migration_batch.success_count,
                       failed=migration_batch.failure_count)
            
            return migration_batch
            
        except Exception as e:
            logger.error("Batch table conversion failed", batch_id=batch_id, error=str(e))
            # Create a failed batch
            empty_results = []
            if isinstance(tables, TableDefinitionModel):
                empty_results = [TableConversionResult(
                    original_table=tables,
                    converted_ddl=f"-- ERROR: Batch conversion failed: {str(e)}",
                    conversion_success=False,
                    warnings=[f"Batch conversion error: {str(e)}"]
                )]
            else:
                empty_results = [TableConversionResult(
                    original_table=table,
                    converted_ddl=f"-- ERROR: Batch conversion failed: {str(e)}",
                    conversion_success=False,
                    warnings=[f"Batch conversion error: {str(e)}"]
                ) for table in tables]
            
            return TableMigrationBatch(
                batch_id=batch_id,
                tables=empty_results
            )

    def get_all_tables_with_definitions(self, schema: Optional[str] = None) -> List[TableDefinitionModel]:
        """
        Get complete definitions for all tables in a schema or database
        :param schema: Optional schema filter
        :return: List of complete table definitions
        """
        # Get list of tables
        table_names = self.list_tables(schema)
        
        table_definitions = []
        for full_table_name in table_names:
            schema_name, table_name = full_table_name.split('.', 1)
            
            try:
                table_def = self.get_table_definition(table_name, schema_name)
                table_definitions.append(table_def)
                
                logger.info("Retrieved table definition",
                          table=f"{schema_name}.{table_name}",
                          columns=len(table_def.columns),
                          indexes=len(table_def.indexes),
                          constraints=len(table_def.constraints))
                
            except Exception as e:
                logger.error("Failed to get table definition",
                           table=f"{schema_name}.{table_name}",
                           error=str(e))
        
        return table_definitions

    @staticmethod
    def write_sql(sql: str, function_name: str, directory:str="temp"):
        with open(os.path.join(directory, function_name+".sql"), "w") as file:
            file.write(sql)