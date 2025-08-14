#!/usr/bin/env python3
import argparse
import structlog
import os
import asyncio

from dotenv import load_dotenv
from typing import Optional

from tools.database.postgres import PostgreSQL
from tools.database.sqlserver import SQLServer

logger = structlog.get_logger(__name__)
load_dotenv()

async def procedure_conversion(schema: str,
                               procedure: Optional[str]=None,
                               batch_size: Optional[int]=10,
                               source_dsn: str=None,
                               target_dsn: str=None):

    # # Database connection strings
    # source_dsn = os.environ.get("SQLSERVER_URI")
    # target_dsn = os.environ.get("POSTGRES_URI")
    #
    # if not source_dsn or not target_dsn:
    #     print("Please set SQL_SERVER_DSN and POSTGRESQL_DSN environment variables")
    #     return

    # Note: In a real scenario, you would use actual connection strings
    print("=== Enhanced SQL Server to PostgreSQL Procedure Migration Demo ===\n")

    # Example procedure definitions (in real usage, these would come from SQLServer.list_procedure())
    try:
        sql_server = SQLServer(source_dsn)
        if not procedure:
            procedures = sql_server.list_procedure(schema=schema)
        else:
            procedures = sql_server.get_procedure_dependencies(schema=schema, procedure_name=procedure)

        print("1. Analyzing T-SQL Procedure Complexity...")
        print("-"*50)

        # Analyze conversion complexity
        complexity_analysis = sql_server.analyze_conversion_complexity(procedures)
        print(f"Total Procedures: {complexity_analysis['total_procedures']}")
        print(f"Average Complexity: {complexity_analysis['average_complexity']:.2f}")
        print(f"Estimated Conversion Time: {complexity_analysis['estimated_conversion_time']}")
        print(f"\nFeature Summary:")
        for feature, count in complexity_analysis['feature_summary'].items():
            if count > 0:
                print(f"  - {feature.replace('_', ' ').title()}: {count}")

        if complexity_analysis['high_complexity_procedures']:
            print(f"\nHigh Complexity Procedures:")
            for proc in complexity_analysis['high_complexity_procedures']:
                print(f"  - {proc['name']}: Score {proc['complexity_score']:.1f}")
                for issue in proc['issues']:
                    print(f"    * {issue}")

        print("\n2. Converting Procedures to PostgreSQL...")
        print("-" * 50)

        try:
            migration_batch = await sql_server.convert_procedures_to_postgresql(procedures, batch_size=10)

            print(f"Conversion Results:")
            print(f"  - Batch ID: {migration_batch.batch_id}")
            print(f"  - Success Rate: {migration_batch.success_rate:.1f}%")
            print(f"  - Successful: {migration_batch.success_count}")
            print(f"  - Failed: {migration_batch.failure_count}")

            # Display conversion results for each procedure
            for i, result in enumerate(migration_batch.procedures):
                print(f"\n--- Procedure {i + 1}: {result.original_procedure.procedure_name} ---")
                print(f"Conversion Success: {result.conversion_success}")
                print(f"Complexity Score: {result.analysis.get('complexity_score', 'N/A')}")

                if result.warnings:
                    print("Warnings:")
                    for warning in result.warnings:
                        print(f"  - {warning}")

                if result.conversion_success:
                    print("Converted PostgreSQL Function:")
                    print("```sql")
                    # Show first few lines of converted code
                    lines = result.converted_code.split('\n')[:10]
                    for line in lines:
                        print(line)
                    if len(result.converted_code.split('\n')) > 10:
                        print("... (truncated)")
                    print("```")

            print("\n3. PostgreSQL Deployment and Execution...")
            print("-" * 50)

            try:
                postgresql = PostgreSQL(target_dsn)

                # Deploy converted procedures
                print("Deploying converted procedures to PostgreSQL...")
                deployment_results = postgresql.deploy_converted_procedures(
                    migration_batch
                )

                print(f"\nDeployment Results:")
                print(f"  - Total Procedures: {deployment_results['deployment_summary']['total_procedures']}")
                print(f"  - Successfully Deployed: {deployment_results['deployment_summary']['successful_deployments']}")
                print(f"  - Failed Deployments: {deployment_results['deployment_summary']['failed_deployments']}")
                print(f"  - Success Rate: {deployment_results['deployment_summary']['success_rate']}")

                for success in deployment_results["successful_deployments"]:
                    print(f"  ✓ {success['procedure_name']} -> {success['schema']}")

                for failure in deployment_results["failed_deployments"]:
                    print(f"  ✗ {failure['procedure_name']}: {failure['reason']}")

                # print("\n4. Custom SQL Execution Example...")
                # print("-" * 50)
                #
                # # Execute some test queries
                # test_queries = [
                #     ("SELECT current_database()", "Get current database"),
                #     ("SELECT version()", "Get PostgreSQL version"),
                #     (f"SELECT count(*) FROM information_schema.routines WHERE routine_schema = '{schema}'",
                #      "Count converted functions")
                # ]
                #
                # for query, description in test_queries:
                #     print(f"\n{description}:")
                #     print(f"Query: {query}")
                #
                #     result = postgresql.execute_sql(query)
                #     if result['success']:
                #         print(f"Result: {result['result']}")
                #     else:
                #         print(f"Error: {result['error']}")

            except Exception as pg_error:
                logger.error(f"PostgreSQL operation failed: {str(pg_error)[:200]}...")
                print("Note: This is expected when running without actual database connection.")

        except Exception as conversion_error:
            logger.error("Conversion simulation", error=str(conversion_error)[:100])

    except Exception as sql_error:
        logger.error("SQL Server connection simulation", error=sql_error)

async def table_conversion(schema: str, table: Optional[str]=None, source_dsn: str=None, target_dsn: str=None):
    sql_server = SQLServer(source_dsn)
    postgresql = PostgreSQL(target_dsn)

    try:
        print("=== Enhanced SQL Server to PostgreSQL Table Migration Demo ===\n")
        print("=" * 50)

        if table:
            print(f"\n🔍 Getting table definitions from table: {table} in schema: {schema}")
            table_definitions = sql_server.get_table_definitions(table)
            if not table_definitions:
                print(f"Table {table} not found in schema: {schema}")
                return
        else:
            print(f"\n🔍 Getting table definitions from schema: {schema}")
            table_definitions = sql_server.get_all_tables_with_definitions(schema)
            print(f"Found {len(table_definitions)} tables")

        for table_def in table_definitions[:3]:  # Show first 3 tables
            print(f"  📊 Table: {table_def.schema_name}.{table_def.table_name}")
            print(f"     Columns: {len(table_def.columns)}, Indexes: {len(table_def.indexes)}, Constraints: {len(table_def.constraints)}")

            # Analyze complexity
            analysis = sql_server.analyze_table_complexity(table_def)
            print(f"     Complexity Score: {analysis.complexity_score}")
            if analysis.potential_issues:
                print(f"     Issues: {', '.join(analysis.potential_issues[:2])}")

        if not table_definitions:
            print("No tables found to migrate")
            return

        # Step 3: Convert tables to PostgreSQL
        print(f"\n🔄 Converting {len(table_definitions)} tables to PostgreSQL...")

        migration_batch = await sql_server.convert_tables_to_postgresql(table_definitions)

        print(f"✅ Conversion completed!")
        print(f"   Success Rate: {migration_batch.success_rate:.1f}%")
        print(f"   Successful: {migration_batch.success_count}")
        print(f"   Failed: {migration_batch.failure_count}")

        # Show conversion details
        print("\n📝 Conversion Results:")
        for result in migration_batch.tables[:3]:  # Show first 3
            status = "✅" if result.conversion_success else "❌"
            table_name = result.original_table.table_name
            print(f"  {status} {table_name}")

            if result.warnings:
                print(f"     Warnings: {', '.join(result.warnings[:2])}")

            if result.data_type_mappings:
                print(f"     Data Type Mappings: {len(result.data_type_mappings)} types converted")

        # Step 4: Show sample converted DDL
        if migration_batch.tables and migration_batch.tables[0].conversion_success:
            print(f"\n📄 Sample converted DDL for {migration_batch.tables[0].original_table.table_name}:")
            sample_ddl = migration_batch.tables[0].converted_ddl
            print("   " + "\n   ".join(sample_ddl.split('\n')[:10]))  # Show first 10 lines
            if len(sample_ddl.split('\n')) > 10:
                print("   ... (truncated)")

        print("\n🚢 Deploying tables to PostgreSQL...")

        # Deploy the converted tables
        deployment_results = postgresql.deploy_converted_tables(
            migration_batch,
            # target_schema="Application",  # Deploy to a separate schema
            create_schema_if_not_exists=True
        )

        print(f"✅ Deployment completed!")
        print(f"   Success Rate: {deployment_results['deployment_summary']['success_rate']}")
        print(f"   Successful: {deployment_results['deployment_summary']['successful_deployments']}")
        print(f"   Failed: {deployment_results['deployment_summary']['failed_deployments']}")

        # Show deployment details
        if deployment_results['successful_deployments']:
            print("\n🎉 Successfully deployed tables:")
            for deploy_result in deployment_results['successful_deployments'][:5]:
                print(f"  ✅ {deploy_result['schema']}.{deploy_result['table_name']}")

        if deployment_results['failed_deployments']:
            print("\n⚠️  Failed deployments:")
            for failed_result in deployment_results['failed_deployments'][:3]:
                print(f"  ❌ {failed_result['table_name']}: {failed_result['reason']}")


        print(f"\n🎯 Migration Summary:")
        print(f"   Total Tables: {len(table_definitions)}")
        print(f"   Conversion Success Rate: {migration_batch.success_rate:.1f}%")
        print(f"   Deployment Success Rate: {deployment_results['deployment_summary']['success_rate']}")
        print(f"   Batch ID: {migration_batch.batch_id}")
        print(f"\n📁 SQL files saved to temp/ directory")

    except Exception as e:
        logger.error(f"Migration failed: {str(e)}")
        raise

async def main(args):

    # Database connection strings
    source_dsn = os.environ.get("SQLSERVER_URI")
    target_dsn = os.environ.get("POSTGRES_URI")

    if not source_dsn or not target_dsn:
        print("Please set SQL_SERVER_DSN and POSTGRESQL_DSN environment variables")
        return

    if args.process == "procedure":
        if args.procedure:
            await procedure_conversion(args.schema, args.procedure, source_dsn=source_dsn, target_dsn=target_dsn)
        else:
            await procedure_conversion(args.schema, source_dsn=source_dsn, target_dsn=target_dsn)

    else:
        if args.table:
            await table_conversion(args.schema, args.table, source_dsn=source_dsn, target_dsn=target_dsn)
        else:
            await table_conversion(args.schema, source_dsn=source_dsn, target_dsn=target_dsn)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Database Conversion Intelligence Tools')
    parser.add_argument('-r', '--process', required=True, choices=["table", "procedure"] ,help='Process type')
    parser.add_argument('-s', '--schema', required=True, help='Schema name')
    parser.add_argument('-t', '--table', required=False, help='Table name')
    parser.add_argument('-p', '--procedure', required=False, help='Procedure name')
    args = parser.parse_args()
    asyncio.run(main(args))


